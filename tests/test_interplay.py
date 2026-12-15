"""Where two governor features meet: the order file, `after` lists, scaled lane caps, memory
danger alerts, quota copies and idle reports. Fake queue, manual clock, no process started."""

from dataclasses import replace

from trefoil.danger import DangerSettings
from trefoil.wiring import read_decision_log

from test_quota_requeue import GROUPS, ON, CopyQueue
from test_wiring import TIME_BOX, LoggingPueue, task_folder, wired, write_config

ORDERED = '[governor]\norder_file = "release-order.toml"\n'
EXHAUSTED = "RESOURCE_EXHAUSTED. Resets in 37 minutes."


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
                                      "scale = [{ ram_free_mb_below = 999999, cap = 1 }]\n")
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
