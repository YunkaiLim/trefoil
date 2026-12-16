"""Where two governor features meet: the order file, `after` lists, scaled lane caps, memory
danger alerts, quota copies, idle reports, paused groups and partial results. Fake queue,
manual clock, no process started."""

import json
import os
from dataclasses import replace

from trefoil.danger import DangerSettings
from trefoil.governor import HOLD, RELEASE
from trefoil.report import ReportSettings
from trefoil.wiring import compose_report, read_decision_log

from test_quota_requeue import GROUPS, ON, CopyQueue
from test_wiring import TIME_BOX, LoggingPueue, task_folder, wired, write_config

ORDERED = '[governor]\norder_file = "release-order.toml"\n'
EXHAUSTED = "RESOURCE_EXHAUSTED. Resets in 37 minutes."
# a paused group the owner force-starts (D77), a release script's JSON order file (D75), done markers (D76)
FORCED = ('[governor]\nanswer_files = ["DONE.txt", "REPORT.md", "NEEDS_LEAD.md"]\norder_file = "release-order.json"\n\n'
          '[governor.groups_paused]\nheavy = "force-start"\n')
RELEASE_SCRIPT = {  # the release script's own shape: id, why, after_done, and a key of its own
    "generated_at": "2026-01-05T12:00:00Z",
    "order": [{"id": 1, "why": "the schema first", "after_done": None},
              {"id": 2, "why": "the importer reads the new schema", "after_done": 1}],
}
FILE_WHY = "(order file release-order.json: the importer reads the new schema)"


def idle_rows(path):
    return [row for row in read_decision_log(path) if row.get("event") == "idle"]


def exhausted_queue(root, clock, config, folder=None):
    """Task 1 ran in the codex lane and ended on its quota; the governor has not seen the end yet."""
    queue = CopyQueue(clock, {"agents": 2, "first": 1, "second": 1})
    queue.add(1, "Running", started=clock(), label="job", folder=folder, root=root)
    queue.logs[1] = EXHAUSTED
    gov = wired(root, clock, queue, config)
    gov.tick("run")
    queue.finish(1, {"Failed": 1})
    return gov, queue


# -- quota copies (D41) meet the order file and `after` -----------------------------------


def test_a_quota_copy_is_stashed_not_delayed_while_an_order_file_is_in_use(root, clock):
    config = write_config(root, lanes=ON, groups=GROUPS, extra=ORDERED)
    (root / "release-order.toml").write_text('order = ["job-rq"]\n', encoding="utf-8")
    name = task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "medium")
    gov, queue = exhausted_queue(root, clock, config, folder=name)
    result = gov.tick("run")
    assert not result.errors
    [args] = queue.adds
    assert "--stashed" in args and "--delay" not in args  # the queue itself never starts it past the order file
    assert "stashed until the governor admits it after" in result.outcomes[0].notes[-1]

    # the copy waits for the lane hold like any task, then goes at its place in the file
    queue.add(3, label="job-rq", folder=name, root=root)
    held = gov.tick("run")
    assert held.released == () and any("is out of quota until" in reason for reason in held.decision(3).reasons)
    clock.advance(minutes=38)
    assert gov.tick("run").released == (3,)


def test_a_quota_copy_of_a_task_with_an_after_list_is_stashed_not_delayed(root, clock):
    config = write_config(root, lanes=ON, groups=GROUPS)
    name = task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "medium")
    (root / "work" / name / "AFTER.txt").write_text("7\n", encoding="utf-8")
    gov, queue = exhausted_queue(root, clock, config, folder=name)
    assert not gov.tick("run").errors
    [args] = queue.adds
    assert "--stashed" in args and "--delay" not in args


def test_without_an_order_file_or_after_list_the_copy_is_delayed_as_before(root, clock):
    config = write_config(root, lanes=ON, groups=GROUPS)
    gov, queue = exhausted_queue(root, clock, config)
    assert not gov.tick("run").errors
    [args] = queue.adds
    assert args[1:3] == ["--delay", "2220"]


# -- idle reports meet scaled lane caps and memory danger lines ------------------------------


def test_a_lane_at_its_scaled_cap_is_not_reported_idle(root, clock):
    # shadow leaves the group's parallel at 2, so only the scaled cap says the lane is full
    config = write_config(root, lanes="[lanes.codex]\nmax_parallel = 2\n"
                                      "scale = [{ ram_free_mb_below = 999999, cap = 1 }, "
                                      "{ ram_free_mb_at_least = 9999999, cap = 2 }]\n")
    queue = LoggingPueue(clock)
    queue.add(1, "Running", started=clock())
    gov = wired(root, clock, queue, config)
    gov.tick("shadow")
    clock.advance(minutes=11)
    assert not gov.tick("shadow").idle and not idle_rows(gov.log_path)


def test_no_lane_is_reported_idle_while_a_memory_danger_line_is_crossed(root, clock):
    # the fake machine has 28000 MB of RAM free
    config = write_config(root, extra="[report]\nidle_minutes = 2\ndanger_ram_free_mb = 30000\n")
    queue = LoggingPueue(clock)
    gov = wired(root, clock, queue, config)
    first = gov.tick("shadow")
    notes = [note for note in first.notes if "no lane is reported idle" in note]
    assert len(notes) == 1 and "free RAM 28000 MB is below the danger line of 30000 MB" in notes[0]
    clock.advance(minutes=5)
    second = gov.tick("shadow")
    assert not second.idle and not idle_rows(gov.log_path)
    assert not any("no lane is reported idle" in note for note in second.notes)  # said once per danger episode


def test_the_idle_timer_starts_over_once_the_danger_has_passed(root, clock):
    config = write_config(root, extra="[report]\nidle_minutes = 2\ndanger_ram_free_mb = 30000\n")
    gov = wired(root, clock, LoggingPueue(clock), config)
    gov.tick("shadow")
    clock.advance(minutes=5)
    gov.tick("shadow")
    # the owner lowers the danger line: a new governor would read it; here the setting is swapped in place
    gov.report_settings = replace(gov.report_settings, danger=DangerSettings())
    assert not gov.tick("shadow").idle  # the episode starts now, not five minutes ago
    clock.advance(minutes=3)
    [event] = gov.tick("shadow").idle
    assert event.lane == "codex" and event.idle_minutes == 3


def test_idle_is_reported_as_before_with_no_danger_line_crossed(root, clock):
    config = write_config(root, extra="[report]\nidle_minutes = 2\ndanger_ram_free_mb = 6000\n")
    gov = wired(root, clock, LoggingPueue(clock), config)
    gov.tick("shadow")
    clock.advance(minutes=3)
    assert [event.lane for event in gov.tick("shadow").idle] == ["codex"]


# -- a force-started paused group meets the order file's after_done and a partial result ---------


def stamped(path, moment, text):
    """Write ``text`` and give the file the time ``moment``: the run's own window reads it (D76)."""
    path.write_text(text, encoding="utf-8")
    os.utime(path, (moment.timestamp(), moment.timestamp()))


def test_a_partial_predecessor_named_by_after_done_keeps_its_follower_held_in_a_force_started_group(root, clock):
    config = write_config(root, lanes="[lanes.codex]\nmax_parallel = 2\n", groups='heavy = "codex"', extra=FORCED)
    (root / "release-order.json").write_text(json.dumps(RELEASE_SCRIPT), encoding="utf-8")
    queue = LoggingPueue(clock, {"heavy": 8})
    queue.groups["heavy"]["status"] = "Paused"  # kept paused by the owner, who starts its tasks one by one
    queue.add(1, group="heavy", folder=task_folder(root, "schema", f"Move the tables.\n{TIME_BOX}\n", "low"), root=root)
    queue.add(2, group="heavy", folder=task_folder(root, "importer", f"Port the importer.\n{TIME_BOX}\n", "low"),
              root=root)
    gov = wired(root, clock, queue, config)

    # #47: the paused group is no hold reason; #1 is started by id, never enqueued behind the paused group
    first = gov.tick("run")
    assert (first.decision(1).action, first.decision(1).via) == (RELEASE, "start")
    assert any('groups_paused.heavy = "force-start"' in note for note in first.decision(1).notes)
    # #45: the file's after_done holds #2 until #1 succeeded, and the file's why goes with the wait
    assert first.decision(2).action == HOLD
    assert [reason for reason in first.decision(2).reasons if reason.startswith("waiting for #1 (")] == [
        f"waiting for #1 (Stashed) {FILE_WHY}"]
    assert ["start", "1"] in queue.release_calls
    assert not any(call[0] == "enqueue" for call in queue.release_calls)
    assert not [note for note in first.notes if note.startswith("restart hazard")]  # nothing sits queued (#44)

    # #46: the queue says Success, but the done marker says partial: #2 stays held, with the file's why
    clock.advance(minutes=20)
    stamped(root / "work" / "schema" / "DONE.txt", clock(), "PARTIAL: the tables moved, the backfill did not\n")
    queue.finish(1)
    clock.advance(minutes=1)
    second = gov.tick("run")
    [outcome] = second.outcomes
    assert (outcome.decision, outcome.failure_class, outcome.handling) == ("failed", "partial", "block_dependents")
    held = second.decision(2)
    assert held.action == HOLD
    [wait] = [reason for reason in held.reasons if reason.startswith("waiting for #1")]
    assert "only partly done (DONE.txt: PARTIAL: the tables moved" in wait and wait.endswith(FILE_WHY)
    assert ["start", "2"] not in queue.release_calls

    report = compose_report(config, read_decision_log(gov.log_path), gov.tasks, clock(), settings=gov.settings,
                            report_settings=ReportSettings(), groups=gov.queue_groups).to_dict()
    assert report["failed_by_class"] == {"partial": ["1"]}
    [listed] = [item for item in report["held"] if item["id"] == "2"]
    assert any("only partly done" in reason and reason.endswith(FILE_WHY) for reason in listed["reasons"])
    assert [(item["group"], item["mode"]) for item in report["groups"]["paused"]] == [("heavy", "force-start")]

    # a reviewer says the request is met: #2 goes, again by id, and the group stays paused
    clock.advance(minutes=5)
    stamped(root / "work" / "schema" / "REQUEST_CHECK.md", clock(), "Request check: met - the backfill ran by hand.\n")
    third = gov.tick("run")
    assert (third.decision(2).action, third.decision(2).via) == (RELEASE, "start")
    assert ["start", "2"] in queue.release_calls and queue.groups["heavy"]["status"] == "Paused"
    assert not any(call[0] in ("enqueue", "kill", "pause", "restart", "remove", "reset", "clean")
                   for call in queue.release_calls)
