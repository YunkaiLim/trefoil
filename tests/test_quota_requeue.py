"""D41 against a fake external queue. No client process is started."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from trefoil.config import ConfigError
from trefoil.jobqueue import JobQueue
from trefoil.wiring import read_decision_log

from test_wiring import LoggingPueue, wired, write_config

ON = "[lanes.codex]\nrequeue_on_quota = true\n"
FALLBACK = ON + 'fallback_lanes = ["claude", "gemini"]\n'
GROUPS = 'agents = "codex"\nfirst = "claude"\nsecond = "gemini"'


class CopyQueue(LoggingPueue):
    def __call__(self, argv, **kwargs):
        if argv[1] != "add" or "add" in self.failing:
            return super().__call__(argv, **kwargs)
        self.calls.append(list(argv[1:]))
        return SimpleNamespace(returncode=0, stdout="3\n", stderr="")

    @property
    def adds(self):
        return [args for args in self.calls if args[0] == "add"]


def setup_queue(root, clock, lanes=ON):
    config = write_config(root, lanes=lanes, groups=GROUPS)
    queue = CopyQueue(clock, {"agents": 2, "first": 1, "second": 1})
    queue.add(1, "Running", started=clock(), label="job", root=root / "path with spaces")
    queue.set(1, command='python tool.py --arg "A & B"')
    queue.logs[1] = "RESOURCE_EXHAUSTED. Resets in 37 minutes."
    gov = wired(root, clock, queue, config)
    gov.tick("run")
    queue.finish(1, {"Failed": 1})
    return gov, queue, config


@pytest.mark.parametrize("lanes", ["[lanes.codex]", "[lanes.codex]\nrequeue_on_quota = false"])
def test_disabled_still_holds_without_an_add(root, clock, lanes):
    gov, queue, config = setup_queue(root, clock, lanes)
    assert not config.lane("codex").requeue_on_quota
    assert gov.tick("run").outcomes[0].hold_lane_until == clock() + timedelta(minutes=37)
    assert not queue.adds


def test_delayed_copy_exact_command_once_across_restart_and_no_chain(root, clock):
    gov, queue, config = setup_queue(root, clock)
    queue.add(2, "Running", started=clock())
    originals = {i: t.copy() for i, t in queue.tasks.items()}
    clock.advance(seconds=10.2)
    result = gov.tick("run")
    assert not result.errors
    assert queue.adds == [["add", "--delay", "2210", "--print-task-id", "--group", "agents",
                           "--label", "job-rq", "--working-directory", str(root / "path with spaces"),
                           "--", 'python tool.py --arg "A & B"']]
    assert json.loads(gov.seen_path.read_text())["seen"]["1"]
    assert "new task 3" in result.outcomes[0].notes[-1]
    queue.add(3, label="job-rq", enqueue_at=clock() + timedelta(seconds=2210))
    restarted = wired(root, clock, queue, config)
    assert restarted.tick("run").decision(3).action == "skip"
    assert all(queue.tasks[i] == before for i, before in originals.items())
    assert {args[0] for args in queue.calls} <= {"status", "log", "add"}
    clock.advance(minutes=38)
    queue.logs[3] = queue.logs[1]
    queue.finish(3, {"Failed": 1})
    assert restarted.tick("run").outcomes[0].failure_class == "quota"
    assert len(queue.adds) == 1


@pytest.mark.parametrize("block,expected", [
    ("none", "first"), ("persisted", "second"), ("same tick", "second"),
    ("paused", "second"), ("all", "agents"),
])
def test_first_governed_unheld_fallback(root, clock, block, expected):
    gov, queue, config = setup_queue(root, clock, FALLBACK)
    db = JobQueue(config.db_path, clock=clock)
    if block in ("persisted", "all"):
        db.hold_lane("claude", clock() + timedelta(hours=1))
    if block == "all":
        db.hold_lane("gemini", clock() + timedelta(hours=2))
    if block == "same tick":
        queue.add(2, "Done", group="first", result={"Failed": 1})
        queue.logs[2] = queue.logs[1]
    if block == "paused":
        queue.groups["first"]["status"] = "Paused"
    assert not gov.tick("run").errors
    [args] = queue.adds
    assert args[args.index("--group") + 1] == expected
    assert ("--delay" in args) == (expected == "agents")
    assert ("--stashed" in args) == (expected != "agents")
    assert db.holds()["codex"] == clock() + timedelta(minutes=37)


def test_shadow_logs_plan_only_and_does_not_consume_run_state(root, clock):
    run, queue, config = setup_queue(root, clock)
    queue.set(1, status="Running")
    shadow = wired(root, clock, queue, config)
    shadow.tick("shadow")
    queue.finish(1, {"Failed": 1})
    shadow.tick("shadow")
    shadow.tick("shadow")
    plans = [row for row in read_decision_log(shadow.log_path) if "would re-queue" in str(row)]
    assert len(plans) == 1 and not queue.adds
    assert not run.tick("run").errors
    assert len(queue.adds) == 1


def test_persisted_longer_hold_beats_a_shorter_hint(root, clock):
    gov, queue, config = setup_queue(root, clock)
    JobQueue(config.db_path, clock=clock).hold_lane("codex", clock() + timedelta(hours=5))
    assert not gov.tick("run").errors
    assert queue.adds[0][1:3] == ["--delay", "18000"]


def test_expired_hold_and_no_label(root, clock):
    gov, queue, _ = setup_queue(root, clock)
    queue.set(1, label=None)
    clock.advance(hours=1)
    assert not gov.tick("run").errors
    [args] = queue.adds
    assert "--delay" not in args and "1-rq" in args


def test_no_add_on_nonquota_or_foreign_task(root, clock):
    gov, queue, _ = setup_queue(root, clock)
    queue.logs[1] = "Build failed"
    queue.add(2, "Done", group="elsewhere", result={"Failed": 1})
    queue.logs[2] = "quota reached"
    assert gov.tick("run").outcomes[0].failure_class == "build-broken"
    assert not queue.adds


def test_seen_write_must_succeed_before_add(root, clock, monkeypatch):
    gov, queue, _ = setup_queue(root, clock)
    with monkeypatch.context() as patch:
        patch.setattr(gov, "_save_json", lambda *args: False)
        assert "cannot save" in gov.tick("run").errors[0]
        assert not queue.adds
    assert not gov.tick("run").errors and len(queue.adds) == 1


def test_uncertain_add_is_not_repeated(root, clock):
    gov, queue, config = setup_queue(root, clock)
    queue.failing.add("add")
    assert "cannot re-queue" in gov.tick("run").errors[0]
    queue.failing.clear()
    wired(root, clock, queue, config).tick("run")
    assert len(queue.adds) == 1


@pytest.mark.parametrize("bad", ['requeue_on_quota = "yes"', 'fallback_lanes = "claude"',
                                 'fallback_lanes = ["missing"]', 'fallback_lanes = ["codex"]'])
def test_invalid_requeue_settings(root, bad):
    with pytest.raises(ConfigError):
        write_config(root, lanes="[lanes.codex]\n" + bad)
