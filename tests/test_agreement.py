"""`trefoil gov agreement`: shadow decisions against the queue's real start times.

Everything is read from synthetic fixtures (tests/fixtures/agreement) or a fake pueue;
no real queue is started."""

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from trefoil import agreement
from trefoil.config import ConfigError
from trefoil.executors import PueueClient
from trefoil.executors.pueue import ExternalTask, parse_status
from trefoil.governor import governor_settings_from_table
from trefoil.wiring import read_decision_log

from conftest import make_config
from test_cli_gov import Cli
from test_governor import FakePueue, governor

FIXTURES = Path(__file__).parent / "fixtures" / "agreement"
UTC = timezone.utc
NOW = datetime(2026, 1, 5, 11, 0, 30, tzinfo=UTC)
GROUPS = {"agents": "codex"}


def t(hour, minute, second=0):
    return datetime(2026, 1, 5, hour, minute, second, tzinfo=UTC)


def fixture():
    tasks, _ = parse_status((FIXTURES / "status.json").read_text(encoding="utf-8"))
    return read_decision_log(FIXTURES / "decisions.jsonl"), tasks


def by_task(report, kind):
    return {item.task: item for item in report.items if item.kind == kind}


def ticks(start, end, every=30, **extra):
    """Heartbeat lines every ``every`` seconds from start up to (not including) end."""
    rows, now = [], start
    while now < end:
        rows.append({"at": now.isoformat(), "mode": "shadow", "event": "tick", "candidates": 0, **extra})
        now += timedelta(seconds=every)
    return rows


def decision(at, task, action, *reasons, mode="shadow"):
    return {"at": at.isoformat(), "mode": mode, "task": task, "decision": action, "lane": "codex", "reasons": list(reasons)}


def task(task_id, start=None, group="agents"):
    return ExternalTask(task_id, group, "Running" if start else "Stashed", start=start)


# -- the fixture: every case at once ------------------------------------------------------


def test_the_fixture_counts_agreements_and_disagreements_on_both_sides():
    rows, tasks = fixture()
    report = agreement.compare(rows, tasks, GROUPS, NOW)
    starts, releases = by_task(report, "start"), by_task(report, "release")

    assert starts[1].agreed is True and releases[1].agreed is True  # shadow released it, it started 40 s later
    assert starts[2].verdict == agreement.TOO_STRICT and starts[2].group == "slot or lock" and not starts[2].unsafe
    assert "lock engine is claimed" in starts[2].shadow
    assert releases[5].verdict == agreement.TOO_LOOSE and releases[5].reality == "did not start: still Stashed"
    assert 10 not in starts  # an ungoverned group is left out
    assert report.tick_seconds == 30 and report.tick_source == "measured"
    assert (len(report.agreements), len(report.disagreements), len(report.unjudged)) == (4, 6, 3)
    assert report.percent == pytest.approx(40.0)
    assert not report.ready


def test_reality_breaking_a_limit_is_unsafe_and_listed_first():
    rows, tasks = fixture()
    report = agreement.compare(rows, tasks, GROUPS, NOW)
    assert [(item.task, item.group) for item in report.unsafe] == [
        (3, agreement.HARDWARE), (4, agreement.HARD_CAP), (11, agreement.HARD_LIMIT)]
    text = agreement.render(report)
    assert text.index("Reality was unsafe here") < text.index("Disagreements by reason")
    assert text.splitlines()[-1].startswith("verdict: not ready to take over: reality broke a hard cap")


def test_a_missing_stretch_and_a_restart_leave_starts_unjudged_and_episodes_separate():
    rows, tasks = fixture()
    report = agreement.compare(rows, tasks, GROUPS, NOW)
    starts, unjudged = by_task(report, "start"), {item.task: item for item in report.unjudged}
    assert "no shadow tick around the start" in unjudged[7].why_unjudged  # started while shadow was stopped
    assert "between two ticks" in unjudged[8].why_unjudged  # shadow never saw it as a candidate
    assert "window has not ended" in unjudged[9].why_unjudged
    assert [(gap.start, gap.end) for gap in report.gaps] == [(t(10, 29, 30), t(10, 40))]
    # task 6: released at 10:24 (no start within 10 min), held, then released again after the restart
    six = [item for item in report.items if item.task == 6 and item.kind == "release"]
    assert [(item.at, item.verdict) for item in six] == [(t(10, 24), agreement.TOO_LOOSE), (t(10, 40), "agree")]
    assert "started 26 min later" in six[0].reality
    assert starts[6].agreed is True


def test_since_limits_both_sides():
    rows, tasks = fixture()
    report = agreement.compare(rows, tasks, GROUPS, NOW, since=t(10, 45))
    assert sorted((item.task, item.kind) for item in report.items) == [
        (6, "release"), (6, "start"), (8, "start"), (9, "release"), (11, "start")]
    # task 6's releases began at 10:40 and went on past --since: they count from 10:45, the first line inside
    six = by_task(report, "release")[6]
    assert (six.at, six.verdict) == (t(10, 45), "agree")
    assert report.gaps == ()


# -- smaller cases built in the test ------------------------------------------------------


def test_full_agreement_is_ready_and_the_threshold_comes_from_the_caller():
    rows = ticks(t(10, 0), t(10, 30))
    rows += [decision(t(10, 1), 1, "release"), decision(t(10, 6), 2, "release")]
    tasks = [task(1, t(10, 1, 20)), task(2, t(10, 6, 5))]
    report = agreement.compare(rows, tasks, GROUPS, t(10, 30))
    assert report.percent == 100.0 and report.ready
    assert report.verdict().startswith("ready to take over: agreement 100.0%")

    rows += [decision(t(10, 10), 3, "hold", "lock engine is claimed by a running task")]
    tasks.append(task(3, t(10, 10, 10)))
    strict = agreement.compare(rows, tasks, GROUPS, t(10, 30), threshold=80)
    assert strict.percent == pytest.approx(80.0) and strict.ready  # 4 of 5, a soft reason, threshold 80
    assert not agreement.compare(rows, tasks, GROUPS, t(10, 30), threshold=95).ready


def test_a_release_followed_by_a_start_in_the_window_agrees_and_a_late_one_does_not():
    rows = ticks(t(10, 0), t(11, 0)) + [decision(t(10, 5), 1, "release")]
    early = agreement.compare(rows, [task(1, t(10, 14))], GROUPS, t(11, 0), window_minutes=10)
    late = agreement.compare(rows, [task(1, t(10, 16))], GROUPS, t(11, 0), window_minutes=10)
    assert by_task(early, "release")[1].agreed is True
    assert by_task(late, "release")[1].verdict == agreement.TOO_LOOSE
    assert by_task(late, "start")[1].verdict == agreement.TOO_STRICT  # shadow's release was 11 min before the start


def test_a_hold_only_for_one_release_per_lane_per_tick_agrees_within_one_tick():
    rows = ticks(t(10, 0), t(10, 10)) + [decision(t(10, 1), 1, "release"),
                                         decision(t(10, 1), 2, "hold", "lane codex already released task 1 in this pass")]
    report = agreement.compare(rows, [task(1, t(10, 1, 5)), task(2, t(10, 1, 5))], GROUPS, t(10, 10))
    assert by_task(report, "start")[2].agreed is True and "next tick" in by_task(report, "start")[2].shadow
    rows.append(decision(t(10, 5), 3, "hold", "lane codex already released task 1 in this pass", "group agents is paused"))
    mixed = agreement.compare(rows, [task(3, t(10, 5, 5))], GROUPS, t(10, 10))
    assert by_task(mixed, "start")[3].verdict == agreement.TOO_STRICT  # another reason too: a real disagreement


def ran(task_id, start, end=None, group="agents"):
    return ExternalTask(task_id, group, "Done" if end else "Running", start=start, end=end, result="Success" if end else None)


def at_ms(hour, minute, second, ms):
    return t(hour, minute, second) + timedelta(milliseconds=ms)


FULL = ("group agents runs 2 of its 2 parallel tasks", "lane codex max_parallel 2 reached")


def test_a_full_group_handover_between_two_ticks_is_not_a_broken_cap():
    # cap 2: task 1 ends 0.1 s before the queue starts task 3 in the freed slot; shadow's last
    # word on task 3 came from the tick before, while tasks 1 and 2 were still running
    rows = ticks(t(10, 0), t(10, 10), every=60) + [decision(t(10, 4), 3, "hold", *FULL)]
    tasks = [ran(1, t(10, 0), at_ms(10, 4, 30, 400)), ran(2, t(10, 0, 10)), ran(3, at_ms(10, 4, 30, 500))]
    report = agreement.compare(rows, tasks, GROUPS, t(10, 10))
    three = by_task(report, "start")[3]
    assert three.agreed is True and not report.unsafe
    assert "by the real start a slot had freed: group agents ran 1 of 2, a task of it ended 0.1 s before" in three.shadow
    assert "lane codex ran 1 of 2" in three.shadow and "next tick" in three.shadow


def test_a_handover_is_still_judged_on_shadows_other_reasons():
    reasons = (*FULL, "needs ROUND_OK.txt in the task folder: round 3 is over the budget of 2")
    rows = ticks(t(10, 0), t(10, 10), every=60) + [decision(t(10, 4), 3, "hold", *reasons)]
    tasks = [ran(1, t(10, 0), at_ms(10, 4, 30, 400)), ran(2, t(10, 0, 10)), ran(3, at_ms(10, 4, 30, 500))]
    three = by_task(agreement.compare(rows, tasks, GROUPS, t(10, 10)), "start")[3]
    assert three.verdict == agreement.TOO_STRICT and not three.unsafe and three.group == agreement.GUARD  # a require guard
    assert three.shadow.startswith("shadow said hold: group agents runs 2 of its 2") and "slot had freed" in three.shadow


def test_a_start_with_no_freed_slot_still_broke_the_cap():
    rows = ticks(t(10, 0), t(10, 10), every=60) + [decision(t(10, 4), 3, "hold", *FULL)]
    # both others still run at the start: the queue really went over the cap
    still = [ran(1, t(10, 0)), ran(2, t(10, 0, 10)), ran(3, at_ms(10, 4, 30, 500))]
    assert [(item.task, item.group) for item in agreement.compare(rows, still, GROUPS, t(10, 10)).unsafe] == [
        (3, agreement.HARD_CAP)]
    # one ended, but only before shadow's decision: shadow's count already knew it
    earlier = [ran(1, t(10, 0), t(10, 3, 50)), ran(2, t(10, 0, 10)), ran(4, t(10, 3, 55)), ran(3, at_ms(10, 4, 30, 500))]
    assert [item.task for item in agreement.compare(rows, earlier, GROUPS, t(10, 10)).unsafe] == [3]
    # one ended after the decision, but another took that slot first: still two running at the start
    taken = [ran(1, t(10, 0), t(10, 4, 20)), ran(2, t(10, 0, 10)), ran(4, t(10, 4, 25)), ran(3, at_ms(10, 4, 30, 500))]
    report = agreement.compare(rows, taken, GROUPS, t(10, 10))
    assert [item.task for item in report.unsafe] == [3] and "slot had freed" not in report.unsafe[0].shadow


def test_a_full_lane_counts_every_group_of_that_lane():
    groups = {"agents": "codex", "batch": "codex"}
    rows = ticks(t(10, 0), t(10, 10), every=60) + [decision(t(10, 4), 3, "hold", "lane codex max_parallel 2 reached")]
    freed = [ran(1, t(10, 0), at_ms(10, 4, 30, 400), group="batch"), ran(2, t(10, 0, 10)), ran(3, at_ms(10, 4, 30, 500))]
    assert by_task(agreement.compare(rows, freed, groups, t(10, 10)), "start")[3].agreed is True
    # the other group of the lane still runs two: the lane was over its cap
    busy = freed + [ran(5, t(10, 1), group="batch")]
    assert [item.task for item in agreement.compare(rows, busy, groups, t(10, 10)).unsafe] == [3]


# -- the second audit: cases that hid or invented an unsafe start ----------------------------


def test_a_stale_release_does_not_cover_a_later_hardware_hold():
    """Audit 2 (c): release at 10:00, a hold for RAM at 10:01, start at 10:01:20. Shadow's
    latest word before the start was the hold, so the start broke a hardware limit."""
    rows = ticks(t(10, 0), t(10, 10), every=60) + [
        decision(t(10, 0), 3, "release"),
        decision(t(10, 1), 3, "hold", "free RAM 3000 MB is below the 8192 MB minimum"),
    ]
    report = agreement.compare(rows, [ran(3, t(10, 1, 20))], GROUPS, t(10, 10))
    start = by_task(report, "start")[3]
    assert start.agreed is False and start.unsafe and start.group == agreement.HARDWARE
    assert not report.ready
    # the other way round, a release after a hold, still agrees
    rows = ticks(t(10, 0), t(10, 10), every=60) + [
        decision(t(10, 0), 3, "hold", "free RAM 3000 MB is below the 8192 MB minimum"),
        decision(t(10, 1), 3, "release"),
    ]
    assert by_task(agreement.compare(rows, [ran(3, t(10, 1, 20))], GROUPS, t(10, 10)), "start")[3].agreed is True


def test_the_hold_logged_once_before_a_start_is_still_the_one_judged():
    """#49: an unchanged hold is logged once, so shadow's last line may be an hour before the start."""
    rows = ticks(t(10, 0), t(11, 10), every=60) + [
        decision(t(10, 0), 3, "hold", "free RAM 3000 MB is below the 8192 MB minimum")]
    start = by_task(agreement.compare(rows, [ran(3, t(11, 5, 10))], GROUPS, t(11, 10)), "start")[3]
    assert start.unsafe and start.group == agreement.HARDWARE


@pytest.mark.parametrize("reason, group, unsafe", [
    # audit 2 (d): a bare "CPU" in a folder name is not a hardware limit
    ("rework-round-budget [needs ROUND_OK.txt in the task folder]: rounds above the budget need the owner's approval "
     "file (round 3 (folder 'agent_CPU_opt_r3') is over the budget of 2)", agreement.GUARD, False),
    # "quota" in a path does not win over the guard that refused it
    ("refused by a guard: brief-scope-vs-allowed-writes [refuse]: outside write list (C:/work/quota_resume/)",
     agreement.GUARD, False),
    # a require guard has no "guard" in its wording: it is still a guard, not "task folder"
    ("rework-round-budget [needs ROUND_OK.txt in the task folder]: round 6 is over the budget of 2", agreement.GUARD, False),
    ("needs ROUND_OK.txt in the task folder: round 3 is over the budget of 2", agreement.GUARD, False),
    ("owner-words [changed]: the verbatim line differs from the seal; it is held until ...", agreement.GUARD, False),
    ("refused by a guard: time-box-missing [refuse]: no time box (free RAM 3000 MB is below the 8192 MB minimum)",
     agreement.GUARD, False),
    ("refused by a guard: hard-limit [no-weapons]: the brief asks for X; it is not released in any lane (D39)",
     agreement.HARD_LIMIT, True),
    ("CPU at 97% is over the 90% threshold", agreement.HARDWARE, True),
    ("free disk 10000 MB is below the 25600 MB minimum (largest disk growth: #1 t1 +3100 MB in 5 min)",
     agreement.HARDWARE, True),
    ("GPU 0 VRAM used 10708 MB is over the 6000 MB maximum", agreement.HARDWARE, True),
    ("starting it would leave -500 MB of free RAM (minimum 8192 MB) (including 1 warming task)", agreement.HARDWARE, True),
    ("lane codex is out of quota until 2026-01-05 12:00 UTC", "quota", False),
    ("lane codex is held until 2026-01-05 12:00 UTC: task 4 ended with quota (usage limit)", "quota", False),
    ("account team has 12 weighted min left (resets 2026-01-05T12:00:00+00:00)", "quota", False),
    ("waits for task 4 (Running)", "dependency", False),
    ("task folder work/t9 named in the command does not exist, so its brief ...", "task folder", False),
    ("the queue enqueues it by itself at 2026-01-07 10:00 UTC (delayed when submitted)",
     "paused or delayed in the queue", False),
    ("lane codex resumes paused task 4 before it releases new work (CPU bound)", "other", False),
])
def test_reason_groups_are_anchored_on_the_governors_wording(reason, group, unsafe):
    assert agreement.reason_group([reason]) == (group, unsafe)


def test_a_guard_mentioning_cpu_no_longer_blocks_the_takeover():
    rows = ticks(t(10, 0), t(10, 10), every=60) + [decision(
        t(10, 4), 3, "hold", "rework-round-budget [needs ROUND_OK.txt in the task folder]: rounds above the budget "
                             "need the owner's approval file (round 3 (folder 'agent_CPU_opt_r3') is over the budget of 2)")]
    report = agreement.compare(rows, [ran(3, t(10, 4, 30))], GROUPS, t(10, 10))
    assert report.unsafe == [] and report.disagreements[0].group == agreement.GUARD


def test_a_shadow_line_stamped_just_after_the_start_still_sees_the_handover():
    """Audit 2, medium: the clocks may differ by the half tick a decision is allowed after the start."""
    rows = ticks(t(10, 0), t(10, 10), every=60) + [decision(at_ms(10, 4, 31, 0), 3, "hold", *FULL)]
    tasks = [ran(1, t(10, 0), at_ms(10, 4, 30, 400)), ran(2, t(10, 0, 10)), ran(3, at_ms(10, 4, 30, 500))]
    three = by_task(agreement.compare(rows, tasks, GROUPS, t(10, 10)), "start")[3]
    assert three.agreed is True and "a slot had freed" in three.shadow


def test_a_full_shared_account_handover_is_not_a_broken_cap():
    """Audit 2, medium: `account A max_parallel N reached` is judged on the account's lanes."""
    groups = {"g1": "codex", "g2": "codex_alt"}
    accounts = {"codex": "team", "codex_alt": "team"}
    rows = ticks(t(10, 0), t(10, 10), every=60) + [decision(t(10, 4), 3, "hold", "account team max_parallel 2 reached")]
    tasks = [ran(1, t(10, 0), at_ms(10, 4, 30, 400), group="g1"), ran(2, t(10, 0, 10), group="g2"),
             ran(3, at_ms(10, 4, 30, 500), group="g1")]
    report = agreement.compare(rows, tasks, groups, t(10, 10), accounts=accounts)
    assert report.unsafe == [] and by_task(report, "start")[3].agreed is True
    # with both others still running at the start, the account cap was broken
    tasks[0] = ran(1, t(10, 0))
    broken = agreement.compare(rows, tasks, groups, t(10, 10), accounts=accounts)
    assert [item.task for item in broken.unsafe] == [3] and broken.unsafe[0].group == agreement.HARD_CAP
    # without the account map nothing is left out
    assert [item.task for item in agreement.compare(rows, tasks[:0] + [
        ran(1, t(10, 0), at_ms(10, 4, 30, 400), group="g1"), *tasks[1:]], groups, t(10, 10)).unsafe] == [3]


def test_two_starts_in_one_freed_slot_are_one_broken_cap():
    """Audit 2, medium (kept as it is): one slot freed and the queue started two tasks at the same
    moment. One start used the freed slot, the other broke the cap: one unsafe item, and the gate
    is closed. Which of the two is named is decided by task id."""
    rows = ticks(t(10, 0), t(10, 10), every=60) + [decision(t(10, 4), 3, "hold", *FULL),
                                                   decision(t(10, 4), 4, "hold", *FULL)]
    tasks = [ran(1, t(10, 0), at_ms(10, 4, 30, 400)), ran(2, t(10, 0, 10)), ran(3, at_ms(10, 4, 30, 500)),
             ran(4, at_ms(10, 4, 30, 500))]
    report = agreement.compare(rows, tasks, GROUPS, t(10, 10))
    assert [item.task for item in report.unsafe] == [4] and not report.ready


def test_since_measures_the_tick_inside_its_span():
    """Audit 2, medium: a loop that ran every 10 s yesterday and every 60 s today."""
    rows = ticks(t(8, 0), t(8, 33, 20), every=10) + ticks(t(10, 0), t(10, 11), every=60) + [
        decision(t(10, 4), 3, "hold", "group agents is paused")]
    report = agreement.compare(rows, [ran(3, t(10, 4, 30))], GROUPS, t(10, 10), since=t(10, 0))
    assert (report.tick_seconds, report.tick_source) == (60.0, "measured")
    assert report.gaps == () and len(report.judged) == 1 and report.unjudged == []
    assert agreement.compare(rows, [ran(3, t(10, 4, 30))], GROUPS, t(10, 10)).tick_seconds == 10.0  # whole log


def test_since_keeps_a_run_of_releases_that_began_before_it():
    """Audit 2, medium: shadow said release from 9:59 and went on saying it after --since 10:00."""
    rows = ticks(t(9, 55), t(10, 21), every=60) + [
        decision(t(9, 59), 3, "release"), decision(t(10, 0), 3, "release"), decision(t(10, 1), 3, "release")]
    report = agreement.compare(rows, [task(3)], GROUPS, t(10, 20), since=t(10, 0))
    (item,) = report.items
    assert (item.kind, item.at, item.verdict) == ("release", t(10, 0), agreement.TOO_LOOSE)
    assert item.reality == "did not start: still Stashed"


def test_since_limits_the_shadow_tick_count():
    rows = ticks(t(10, 0), t(11, 0), every=60)
    assert agreement.compare(rows, [], GROUPS, t(11, 0)).shadow_ticks == 60
    report = agreement.compare(rows, [], GROUPS, t(11, 0), since=t(10, 30))
    assert report.shadow_ticks == 30 and "shadow ticks 30" in agreement.render(report)
    assert agreement.compare(rows, [], GROUPS, t(10, 15)).shadow_ticks == 16  # none after now


def test_a_task_gone_from_the_queue_is_a_disagreement_with_that_reason():
    rows = ticks(t(10, 0), t(10, 30)) + [decision(t(10, 1), 4, "release")]
    report = agreement.compare(rows, [], GROUPS, t(10, 30))
    assert report.disagreements[0].reality == "no longer in the queue (removed or cleaned)"


def reading_row(at, ram_free, cpu=10.0, vram=1000, **extra):
    return {"at": at.isoformat(), "mode": "shadow", "event": "reading", "ram_free_mb": ram_free, "ram_total_mb": 32000,
            "cpu_percent": cpu, "cpu_avg_percent": cpu,
            "gpus": [{"index": 0, "vram_used_mb": vram, "vram_total_mb": 16000}], **extra}


def test_each_disagreement_shows_the_reading_shadow_had_at_that_moment():
    rows = ticks(t(10, 0), t(10, 30))
    rows += [reading_row(t(10, 0), 9000), reading_row(t(10, 4), 3000, cpu=70.5, vram=15000,
                                                       probe_errors=["the GPU tool answered late"])]
    rows += [decision(t(10, 1), 1, "release"),  # too loose at 10:01: the first reading was in force
             decision(t(10, 5), 2, "hold", "starting it would leave 2000 MB of free RAM (minimum 4000 MB)"),
             decision(t(10, 1), 3, "release")]
    report = agreement.compare(rows, [task(2, t(10, 6)), task(3, t(10, 1, 20))], GROUPS, t(10, 30))
    loose, strict = by_task(report, "release")[1], by_task(report, "start")[2]
    assert loose.reading == "free RAM 9000 MB, CPU avg 10%, GPU 0 VRAM 1000/16000 MB"
    assert strict.reading == ("free RAM 3000 MB, CPU avg 70.5%, GPU 0 VRAM 15000/16000 MB, "
                              "probe error: the GPU tool answered late")
    assert by_task(report, "start")[3].agreed is True and by_task(report, "start")[3].reading == ""  # agreements carry none
    text = agreement.render(report)
    assert "; reading: free RAM 9000 MB" in text and "; reading: free RAM 3000 MB" in text
    assert strict.to_dict()["reading"] == strict.reading


def test_a_disagreement_before_any_reading_row_or_with_a_failed_reading():
    rows = ticks(t(10, 0), t(10, 30)) + [decision(t(10, 1), 1, "release"),
                                          {"at": t(10, 2).isoformat(), "mode": "shadow", "event": "reading",
                                           "missing": True, "probe_errors": ["cannot read the hardware: offline"]},
                                          decision(t(10, 3), 2, "release")]
    report = agreement.compare(rows, [], GROUPS, t(10, 30))
    releases = by_task(report, "release")
    assert releases[1].reading == "" and "reading:" not in agreement.render(report).split("#2")[0]
    assert releases[2].reading == "no reading (cannot read the hardware: offline)"


def test_a_quick_restart_relogs_decisions_without_a_new_episode_or_a_gap():
    rows = ticks(t(10, 0), t(10, 10))
    rows += [decision(t(10, 1), 1, "hold", "group agents is paused"), decision(t(10, 2), 1, "release"),
             decision(t(10, 2, 30), 1, "release"), decision(t(10, 3), 1, "release")]  # restarted at 10:02:30
    rows += [decision(t(10, 2, 30), 2, "hold", "slot engine is full (1 of 1 in use)")]  # re-logged after the restart
    report = agreement.compare(rows, [task(1, t(10, 3, 10))], GROUPS, t(10, 10))
    assert [item.kind for item in report.items if item.task == 1] == ["release", "start"]
    assert report.gaps == () and report.ready


def test_an_old_log_without_heartbeats_shows_quiet_stretches_as_gaps():
    rows = [decision(t(10, 0), 1, "hold", "slot engine is full (1 of 1 in use)"), decision(t(10, 0, 30), 2, "release"),
            decision(t(10, 20), 2, "release")]
    report = agreement.compare(rows, [task(1, t(10, 10))], GROUPS, t(10, 21), tick_seconds=30)
    assert report.tick_source == "given"
    assert "no shadow tick around the start" in report.unjudged[0].why_unjudged
    assert report.gaps[0].start == t(10, 0, 30)


def test_nothing_to_compare_is_not_ready():
    report = agreement.compare([], [task(1, t(10, 1))], GROUPS, t(10, 30))
    assert report.percent is None and not report.ready
    assert "nothing to compare yet" in report.verdict()
    assert "no shadow ticks" in " ".join(report.notes)


def test_run_mode_lines_and_unreadable_times_are_ignored():
    rows = ticks(t(10, 0), t(10, 10)) + [decision(t(10, 1), 1, "release", mode="run"), {"mode": "shadow", "at": "yesterday"}]
    report = agreement.compare(rows, [], GROUPS, t(10, 10))
    assert report.items == ()
    assert "1 shadow line without a readable time" in report.notes[0]


@pytest.mark.parametrize("reasons, group, unsafe", [
    (["lane codex max_parallel 2 reached"], agreement.HARD_CAP, True),
    (["account team max_parallel 3 reached"], agreement.HARD_CAP, True),
    (["gpu-heavy limit reached (1/1 running)"], agreement.HARD_CAP, True),
    (["refused by a guard: effort-cap: high is above lane codex's cap medium"], agreement.HARD_CAP, True),
    (["average CPU 95% is over the 90% maximum; not admitting new jobs"], agreement.HARDWARE, True),
    (["starting it would push used VRAM to 9000 MB on the least-loaded GPU (maximum 6000 MB)"], agreement.HARDWARE, True),
    (["slot engine is full (1 of 1 in use)", "free RAM 100 MB is below the 4000 MB minimum"], agreement.HARDWARE, True),
    (["no hardware reading; nothing is released without one"], "hardware reading missing", False),
    (["refused by a guard: time-box-required: no time box"], "guard", False),
    (['not in the order file (release-order.toml); unlisted tasks are held (unlisted = "hold")'],
     "release order or after", False),
    (["waiting for #12 (Running)"], "release order or after", False),
    (["waiting for something new"], "other", False),
])
def test_reason_groups(reasons, group, unsafe):
    assert agreement.reason_group(reasons) == (group, unsafe)


# -- against the real governor's log ------------------------------------------------------


def test_the_governors_own_shadow_log_agrees_with_a_scheduler_that_does_the_same(root, clock):
    """Shadow next to a scheduler that starts what fits: every start and release agrees."""
    pueue = FakePueue(clock, {"agents": 2})
    for task_id in range(1, 5):
        pueue.add(task_id, status="Queued", root=root)
    gov = governor(root, clock, pueue)
    for _ in range(20):
        gov.tick("shadow")
        pueue.schedule()  # the owner's queue starts what fits its parallel limit
        clock.advance(seconds=30)
        for running in pueue.running():
            if clock() - running["started"] >= timedelta(minutes=3):
                pueue.set(running["id"], status="Done", result="Success")
    rows = read_decision_log(root / ".trefoil" / "governor.jsonl")
    assert any(row.get("event") == "tick" for row in rows)  # quiet ticks still leave a line
    tasks = gov.client.status()
    report = agreement.compare(rows, tasks, GROUPS, clock())
    starts = [item for item in report.items if item.kind == "start"]
    assert len(starts) == 4 and all(item.agreed for item in starts), agreement.render(report)
    assert report.ready, agreement.render(report)


def test_the_governor_writes_a_heartbeat_when_nothing_changed(root, clock):
    pueue = FakePueue(clock)
    pueue.add(1, root=root)
    gov = governor(root, clock, pueue, thresholds={"ram_free_mb_min": 999999})
    gov.tick("shadow")
    clock.advance(seconds=30)
    gov.tick("shadow")
    rows = read_decision_log(root / ".trefoil" / "governor.jsonl")
    assert [row.get("event") or row.get("decision") for row in rows] == ["reading", "hold", "tick"]
    assert rows[2]["candidates"] == 1


def _shadow_run_with_moving_numbers(root, clock):
    """A shadow governor that holds task 1 for free RAM (the number moves a little every tick) and
    task 2 for a full group; the queue then starts task 1 anyway and task 2 in a freed slot."""
    from itertools import cycle

    from test_governor import reading

    queue = FakePueue(clock, {"agents": 1})
    queue.add(1, root=root)
    queue.add(2, root=root, group="solo")
    queue.groups["solo"] = {"status": "Running", "parallel_tasks": 1}
    queue.add(3, "Running", started=clock() - timedelta(minutes=5), root=root, group="solo")
    used = cycle([4000.0, 4012.0, 4003.0, 4020.0])
    gov = governor(root, clock, queue, groups={"agents": "codex", "solo": "claude"},
                   lanes={"codex": {"max_parallel": 2}, "claude": {"max_parallel": 1}},
                   thresholds={"ram_free_mb_min": 30000}, readings=lambda: reading(ram_used=next(used)))
    for minute in range(8):
        gov.tick("shadow")
        clock.advance(seconds=30)
        if minute == 5:
            queue.set(3, status="Done", result="Success", started=queue.tasks[3]["started"])
            queue.tasks[3]["ended"] = clock()
            queue.set(1, status="Running", started=clock() + timedelta(seconds=1))
            queue.set(2, status="Running", started=clock() + timedelta(seconds=1))
    return read_decision_log(gov.log_path), PueueClient(run=queue).status()


def test_agreement_is_the_same_on_a_log_written_with_the_template_dedup(root, clock, monkeypatch, tmp_path):
    """Issue 49: a hold logged once (not on every tick) gives gov agreement the same result."""
    from trefoil import governor as governor_module

    short_rows, tasks = _shadow_run_with_moving_numbers(root, clock)
    monkeypatch.setattr(governor_module, "reason_key", tuple)  # the old key: the text itself
    other = tmp_path / "full"
    other.mkdir()
    full_rows, _ = _shadow_run_with_moving_numbers(other, type(clock)(clock() - timedelta(minutes=4)))
    assert len([row for row in short_rows if row.get("task") == 1]) < len([row for row in full_rows if row.get("task") == 1])

    def verdicts(rows):
        report = agreement.compare(rows, tasks, {"agents": "codex", "solo": "claude"}, clock())
        return [(item.kind, item.task, item.verdict, item.group, item.unsafe) for item in report.items], report.shadow_ticks

    assert verdicts(short_rows) == verdicts(full_rows)
    assert any(item[1] == 1 and item[4] for item in verdicts(short_rows)[0])  # the RAM hold the queue broke


def test_takeover_agreement_min_is_read_and_checked(root):
    config = make_config(root, lanes={"codex": {}})
    assert governor_settings_from_table({}, config).takeover_agreement_min == 95.0
    assert governor_settings_from_table({"takeover_agreement_min": 90}, config).takeover_agreement_min == 90.0
    with pytest.raises(ConfigError, match="takeover_agreement_min must be a percentage"):
        governor_settings_from_table({"takeover_agreement_min": 120}, config)


# -- the command --------------------------------------------------------------------------


class StatusOnly:
    """Answers ``pueue status --json`` with the fixture; any other pueue call fails the test."""

    def __init__(self, text):
        self.text = text
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv[1:]))
        assert list(argv[1:]) == ["status", "--json"], argv
        return SimpleNamespace(returncode=0, stdout=self.text, stderr="")


@pytest.fixture
def command(root):
    (root / "trefoil.toml").write_text('[lanes.codex]\n\n[governor]\ntakeover_agreement_min = 90\n\n'
                                       '[governor.groups]\nagents = "codex"\n', encoding="utf-8")
    (root / ".trefoil").mkdir()
    shutil.copy(FIXTURES / "decisions.jsonl", root / ".trefoil" / "governor.jsonl")
    cli = Cli(root)
    cli.clock.now = NOW
    cli.pueue = StatusOnly((FIXTURES / "status.json").read_text(encoding="utf-8"))
    return cli


def test_the_command_prints_the_report_and_exits_1_when_not_ready(command):
    code, out, err = command("gov", "agreement")
    assert code == 1, err
    assert "compared 10: 4 agree, 6 disagree -> agreement 40.0%" in out
    assert out.rstrip().splitlines()[-1].startswith("verdict: not ready to take over")
    assert command.pueue.calls == [["status", "--json"]]  # it only reads


def test_the_command_takes_since_window_and_json(command):
    code, out, _ = command("gov", "agreement", "--since", "15m", "--window-min", "5", "--json")
    data = json.loads(out)
    assert code == 1
    assert data["since"] == "2026-01-05T10:45:30.000+00:00" and data["window_minutes"] == 5 and data["threshold"] == 90
    assert {item["task"] for item in data["items"]} == {6, 9, 11}
    assert data["unsafe"] == 1 and data["ready"] is False


def test_the_command_refuses_a_bad_since(command):
    code, _, err = command("gov", "agreement", "--since", "yesterday")
    assert code == 2 and "--since" in err
