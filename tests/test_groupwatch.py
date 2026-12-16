"""Paused groups (issue 47), against a fake pueue and a manual clock. Nothing real is started,
stashed or paused, and no group is ever resumed."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from trefoil import agreement
from trefoil.cli import EXIT_OK
from trefoil.config import ConfigError
from trefoil.executors.pueue import ExternalTask, GroupState
from trefoil.governor import HOLD, RELEASE, governor_settings_from_table

from conftest import make_config
from test_cli_gov import Cli
from test_governor import FakePueue, NoReleaseClient, governor, reading
from test_wiring import TIME_BOX, LoggingPueue, task_folder, wired, write_config

FORCE = {"groups_paused": {"heavy": "force-start"}}


@pytest.fixture
def pueue(clock):
    return FakePueue(clock, {"heavy": 8})


def paused_group(pueue, parallel=8):
    pueue.groups["heavy"] = {"status": "Paused", "parallel_tasks": parallel}


def starts(pueue):
    return [call for call in pueue.release_calls if call[0] == "start"]


# -- [governor.groups_paused] -------------------------------------------------------------


def test_the_setting_is_read_and_checked(root):
    config = make_config(root, lanes={"codex": {"max_parallel": 2}})
    settings = governor_settings_from_table({"groups": {"heavy": "codex", "agents": "codex"}, **FORCE}, config)
    assert settings.groups_paused == {"heavy": "force-start"}
    assert settings.force_starts("heavy", GroupState("Paused", 2))
    assert not settings.force_starts("heavy", GroupState("Running", 2))  # only a paused group is force-started
    assert not settings.force_starts("agents", GroupState("Paused", 2))  # unset: "hold"
    with pytest.raises(ConfigError) as caught:
        governor_settings_from_table({"groups": {"heavy": "codex"},
                                      "groups_paused": {"heavy": "resume", "other": "hold"}}, config)
    assert caught.value.problems == ['[governor.groups_paused] heavy must be "hold" or "force-start"',
                                     "[governor.groups_paused] other is not a governed group in [governor.groups]"]


@pytest.mark.parametrize("table", [{}, {"groups_paused": {"heavy": "hold"}}])
def test_hold_holds_every_task_of_a_paused_group(root, clock, pueue, table):
    paused_group(pueue, parallel=2)
    pueue.add(1, group="heavy", root=root)
    pueue.add(2, "Queued", group="heavy", root=root)
    gov = governor(root, clock, pueue, groups={"heavy": "codex"}, table=table)
    result = gov.tick("run")
    assert result.decision(1).action == HOLD and result.decision(1).reasons == ("group heavy is paused",)
    assert result.decision(2).reasons == ("group heavy is paused",) and result.decision(2).via == "stash"
    assert starts(pueue) == [] and not any(call[0] == "enqueue" for call in pueue.release_calls)
    assert pueue.groups["heavy"]["status"] == "Paused"


def test_force_start_releases_task_by_task_up_to_the_lane_cap_and_never_resumes_the_group(root, clock, pueue):
    paused_group(pueue, parallel=8)
    pueue.add(1, "Running", group="heavy", started=clock() - timedelta(minutes=5), root=root)  # force-started earlier
    pueue.add(2, "Paused", group="heavy", started=clock() - timedelta(hours=1), root=root)  # paused with the group
    for task_id in range(3, 8):
        pueue.add(task_id, group="heavy", root=root)
    gov = governor(root, clock, pueue, groups={"heavy": "codex"}, lanes={"codex": {"max_parallel": 3}}, table=FORCE)
    peak = 0
    first = None
    for _ in range(6):
        result = gov.tick("run")
        first = first or result
        pueue.schedule()  # the queue's own scheduler starts nothing in a paused group
        peak = max(peak, len(pueue.running("heavy")))
        clock.advance(seconds=30)
    release = first.decision(3)
    assert release.action == RELEASE and release.via == "start"
    assert any('groups_paused.heavy = "force-start": released task by task with `pueue start 3`' in note
               for note in release.notes)
    assert peak == 3  # the lane cap, counting the task that was already running
    assert starts(pueue) == [["start", "3"], ["start", "4"]]  # one task per call, by id; never `start --group`
    assert not any(call[0] == "enqueue" for call in pueue.release_calls)  # a stashed task is not enqueued first
    assert pueue.groups["heavy"]["status"] == "Paused"
    assert pueue.tasks[2]["status"] == "Paused"  # the group's paused task stays paused
    assert {pueue.tasks[task_id]["status"] for task_id in (5, 6, 7)} == {"Stashed"}

    pueue.set(1, status="Done", result="Success")
    assert gov.tick("run").released == (5,)
    assert starts(pueue)[-1] == ["start", "5"] and pueue.tasks[2]["status"] == "Paused"


def test_force_start_keeps_every_other_check_and_stashes_a_held_queued_task(root, clock, pueue):
    paused_group(pueue, parallel=2)
    pueue.add(1, "Queued", group="heavy", root=root)
    pueue.add(2, "Queued", group="heavy", root=root)
    gov = governor(root, clock, pueue, groups={"heavy": "codex"}, table=FORCE)
    result = gov.tick("run")
    assert result.released == (1,) and result.decision(1).via == "start"
    assert result.decision(2).reasons == ("lane codex already released task 1 in this pass",)
    assert result.decision(2).via == "stash"  # held: it is not left queued behind the paused group
    assert pueue.release_calls == [["start", "1"], ["stash", "2"]]

    short = FakePueue(clock, {"heavy": 2})
    paused_group(short, parallel=2)
    short.add(3, group="heavy", root=root)
    tight = governor(root, clock, short, groups={"heavy": "codex"}, table=FORCE, thresholds={"ram_free_mb_min": 8000},
                     readings=reading(ram_used=26000))
    held = tight.tick("run").decision(3)
    assert held.action == HOLD and held.reasons == ("free RAM 6000 MB is below the 8000 MB minimum",)
    assert short.release_calls == []


def test_force_start_resumes_a_paused_task_only_as_paused_by_governor_allows(root, clock, pueue):
    paused_group(pueue, parallel=3)
    pueue.add(1, "Paused", group="heavy", started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, "Paused", group="heavy", started=clock() - timedelta(hours=1), root=root)
    gov = governor(root, clock, pueue, groups={"heavy": "codex"}, lanes={"codex": {"max_parallel": 3}}, table=FORCE,
                   paused_by_governor=[1])
    result = gov.tick("run")
    assert result.released == (1,) and result.decision(1).via == "start"
    assert result.decision(2) is None  # paused outside the governor: never resumed
    for _ in range(3):
        clock.advance(seconds=30)
        gov.tick("run")
    assert starts(pueue) == [["start", "1"]] and pueue.tasks[2]["status"] == "Paused"
    assert pueue.groups["heavy"]["status"] == "Paused"


def test_shadow_mode_force_start_only_says_what_it_would_start(root, clock, pueue):
    paused_group(pueue, parallel=2)
    pueue.add(1, group="heavy", root=root)
    gov = governor(root, clock, pueue, groups={"heavy": "codex"}, table=FORCE, client=NoReleaseClient(pueue))
    result = gov.tick("shadow")
    assert result.released == (1,) and result.decision(1).via == "start" and result.actions_taken == ()
    assert pueue.release_calls == []


def test_a_force_start_group_that_is_running_releases_as_usual(root, clock, pueue):
    pueue.add(1, group="heavy", root=root)
    gov = governor(root, clock, pueue, groups={"heavy": "codex"}, table=FORCE)
    result = gov.tick("run")
    assert result.decision(1).via == "enqueue"
    assert not any("force-start" in note for note in result.decision(1).notes)


def test_a_paused_force_start_group_with_a_free_slot_can_be_reported_idle(root, clock):
    config = write_config(root, extra='[governor.groups_paused]\nagents = "force-start"\n')
    queue = LoggingPueue(clock)
    queue.groups["agents"]["status"] = "Paused"
    gov = wired(root, clock, queue, config)
    gov.tick("shadow")
    clock.advance(minutes=11)
    assert [event.lane for event in gov.tick("shadow").idle] == ["codex"]


# -- explain, report, doctor and agreement ----------------------------------------------------

HEAVY_CONFIG = """
[lanes.codex]
max_parallel = 2

[governor.groups]
heavy = "codex"
"""


def heavy_cli(root, setting=None):
    extra = f'\n[governor.groups_paused]\nheavy = "{setting}"\n' if setting else ""
    (root / "trefoil.toml").write_text(HEAVY_CONFIG + extra, encoding="utf-8")
    cli = Cli(root)
    cli.pueue.groups = {"heavy": {"status": "Paused", "parallel_tasks": 2}}
    return cli


def boxed(cli, task_id, **kwargs):
    folder = task_folder(cli.root, f"t{task_id}", f"Fix the parser.\n{TIME_BOX}\n", "low")
    return cli.pueue.add(task_id, group="heavy", folder=folder, root=cli.root, **kwargs)


def test_explain_and_the_report_say_the_group_is_paused_and_how_it_releases(root):
    cli = heavy_cli(root, "force-start")
    boxed(cli, 1)
    code, out, _ = cli("gov", "explain", "1")
    assert code == EXIT_OK
    assert ('group heavy (lane codex) is paused; groups_paused.heavy = "force-start": releases go task by task with '
            "`pueue start <id>`, and the group is never resumed") in out
    assert "decision now: release via start" in out
    code, out, _ = cli("report", "--no-deliver")
    assert code == EXIT_OK and "## Queue groups" in out and 'groups_paused.heavy = "force-start"' in out
    data = json.loads(cli("report", "--no-deliver", "--json")[1])
    assert data["groups"]["paused"][0]["mode"] == "force-start"

    cli = heavy_cli(root)
    boxed(cli, 1)
    boxed(cli, 2, status="Paused", started=cli.clock() - timedelta(hours=1))
    code, out, _ = cli("gov", "explain", "1")
    assert 'groups_paused.heavy = "hold" (the default): nothing new is released in it' in out
    assert "1 paused task in it (2) would all resume on `pueue start --group heavy`" in out
    assert "  - group heavy is paused" in out


def test_doctor_notes_starts_in_a_paused_hold_group_once(root):
    cli = heavy_cli(root)
    cli.pueue.add(1, "Running", group="heavy", started=cli.clock() - timedelta(minutes=10), root=root)
    cli.pueue.add(2, "Running", group="heavy", started=cli.clock() - timedelta(minutes=20), root=root)
    cli.pueue.add(3, "Stashed", group="heavy", root=root)
    code, out, _ = cli("doctor")
    note = ('note: group heavy is paused but tasks start in it (force-start by another tool?): '
            'set groups_paused.heavy = "force-start" if that is intended')
    assert code == EXIT_OK and out.count(note) == 1  # one note for the group, not one per task
    report = json.loads(cli("doctor", "--json")[1])["governor"]
    assert len(report["paused_group_notes"]) == 1 and report["paused_groups"][0]["mode"] == "hold"
    assert {call[0] for call in cli.pueue.calls} == {"status"}  # doctor only reads

    cli = heavy_cli(root, "force-start")
    cli.pueue.add(1, "Running", group="heavy", started=cli.clock() - timedelta(minutes=10), root=root)
    out = cli("doctor")[1]
    assert "tasks start in it" not in out and 'groups_paused.heavy = "force-start"' in out

    cli = heavy_cli(root)
    cli.pueue.add(1, "Running", group="heavy", started=cli.clock() - timedelta(hours=2), root=root)
    assert "tasks start in it" not in cli("doctor")[1]  # nothing started in the last hour


def test_agreement_judges_with_the_setting_and_prints_it():
    base = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    rows = [{"at": (base + timedelta(seconds=30 * n)).isoformat(), "mode": "shadow", "event": "tick", "candidates": 1}
            for n in range(20)]
    rows += [{"at": (base + timedelta(minutes=2)).isoformat(), "mode": "shadow", "task": 1, "decision": "hold",
              "lane": "codex", "reasons": ["group heavy is paused"]},
             {"at": (base + timedelta(minutes=2)).isoformat(), "mode": "shadow", "task": 2, "decision": "hold",
              "lane": "codex", "reasons": ["group heavy is paused", "lane codex max_parallel 2 reached"]}]
    tasks = [ExternalTask(1, "heavy", "Running", start=base + timedelta(minutes=3)),
             ExternalTask(2, "heavy", "Running", start=base + timedelta(minutes=3, seconds=5))]
    now = base + timedelta(minutes=20)
    held = agreement.compare(rows, tasks, {"heavy": "codex"}, now)
    assert {item.task: item.verdict for item in held.items if item.kind == "start"} == {
        1: agreement.TOO_STRICT, 2: agreement.TOO_STRICT}
    assert 'paused groups judged with [governor.groups_paused]: heavy = "hold"' in agreement.render(held)

    forced = agreement.compare(rows, tasks, {"heavy": "codex"}, now, groups_paused={"heavy": "force-start"})
    judged = {item.task: item for item in forced.items if item.kind == "start"}
    assert judged[1].agreed is True and 'groups_paused.heavy = "force-start"' in judged[1].shadow
    assert judged[2].verdict == agreement.TOO_STRICT and judged[2].unsafe  # the lane cap still counts
    assert 'heavy = "force-start"' in agreement.render(forced)
    assert forced.to_dict()["groups_paused"] == {"heavy": "force-start"}
