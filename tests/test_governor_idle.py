"""Free-slot episodes driven by a manual clock, fake queue and stub report hook."""

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from trefoil import report
from trefoil.cli import EXIT_OK, EXIT_PROBLEMS
from trefoil.jobqueue import JobQueue
from trefoil.wiring import read_decision_log

from test_cli_gov import CONFIG, Cli
from test_wiring import LoggingPueue, wired, write_config


def rows(path):
    return [row for row in read_decision_log(path) if row.get("event") == "idle"]


@pytest.mark.parametrize("mode", ["run", "shadow"])
def test_spare_slot_strict_default_threshold_once_then_rearm(root, clock, mode):
    config = write_config(root, lanes="[lanes.codex]\nmax_parallel = 2")
    queue = LoggingPueue(clock)
    queue.add(1, "Running", started=clock())
    gov = wired(root, clock, queue, config)
    assert not gov.tick(mode).idle
    clock.advance(minutes=10)
    assert not gov.tick(mode).idle
    clock.advance(seconds=1)
    [event] = gov.tick(mode).idle
    assert event.lane == "codex" and event.backlog == 0 and event.quota_left_percent is None
    clock.advance(hours=1)
    assert not gov.tick(mode).idle
    queue.add(2, "Running", started=clock())
    assert not gov.tick(mode).idle
    queue.finish(2)
    assert not gov.tick(mode).idle
    clock.advance(minutes=11)
    assert len(gov.tick(mode).idle) == 1
    assert [(row["lane"], row["mode"]) for row in rows(gov.log_path)] == [("codex", mode)] * 2


@pytest.mark.parametrize("block", ["Queued", "Paused", "Stashed", "group cap", "lane cap", "paused group",
                                   "absent group", "disabled", "hold", "quota", "account cap", "account budget"])
def test_blocked_or_waiting_lanes_have_no_episode(root, clock, block):
    settings = {
        "disabled": "enabled = false",
        "lane cap": "max_parallel = 1",
        "account cap": 'account = "shared"\n[accounts.shared]\nmax_parallel = 1',
        "account budget": 'account = "shared"\n[accounts.shared]\nbudget_minutes = 5',
        "quota": '[lanes.codex.quota]\nwindow_minutes = 60\nanchor = "2026-01-05T11:30:00Z"\nbudget_minutes = 5',
    }
    config = write_config(root, lanes="[lanes.codex]\n" + settings.get(block, ""))
    queue = LoggingPueue(clock, {"agents": 1 if block == "group cap" else 2})
    if block in ("lane cap", "group cap", "quota", "account cap", "account budget"):
        queue.add(1, "Running", started=clock() - timedelta(minutes=10))
    elif block in ("Queued", "Paused", "Stashed"):
        queue.add(1, block)
    elif block == "paused group":
        queue.groups["agents"]["status"] = "Paused"
    elif block == "absent group":
        queue.groups.clear()
    elif block == "hold":
        JobQueue(config.db_path, clock=clock).hold_lane("codex", clock() + timedelta(hours=1))
    gov = wired(root, clock, queue, config)
    gov.tick("shadow")
    clock.advance(minutes=11)
    assert not gov.tick("shadow").idle and not rows(gov.log_path)


def test_hold_interrupts_episode_and_expiry_starts_a_new_timer(root, clock):
    config = write_config(root, extra="[report]\nidle_minutes = 2")
    queue = LoggingPueue(clock)
    gov = wired(root, clock, queue, config)
    gov.tick("shadow")
    queue.add(1, "Done", result={"Failed": 1})
    queue.logs[1] = "usage limit. Resets in 37 minutes"
    clock.advance(minutes=1)
    gov.tick("shadow")
    clock.advance(minutes=10)
    assert not gov.tick("shadow").idle
    clock.advance(hours=1)
    assert not gov.tick("shadow").idle
    clock.advance(minutes=3)
    assert gov.tick("shadow").idle[0].idle_minutes == 3


def test_new_fallback_copy_suppresses_idle_before_the_next_snapshot(root, clock):
    from test_quota_requeue import FALLBACK, setup_queue

    gov, _, _ = setup_queue(root, clock, FALLBACK)
    clock.advance(minutes=11)
    result = gov.tick("run")
    assert not result.errors
    assert [event.lane for event in result.idle] == ["gemini"]


def test_unwritable_idle_report_keeps_ticking(root):
    text = CONFIG + '\n[report]\nidle_minutes = 0\ndir = "occupied"\nhook = ["stub"]\n'
    (root / "trefoil.toml").write_text(text, encoding="utf-8")
    (root / "occupied").write_text("file", encoding="utf-8")
    cli = Cli(root)
    code, out, _ = cli("gov", "run", "--ticks", "4", "--interval", "30")
    assert code == EXIT_PROBLEMS and out.count("idle report could not be written") == 1
    assert len(cli.sleeps) == 3


def test_one_lane_across_multiple_groups_and_known_quota(root, clock):
    config = write_config(root, groups='agents = "codex"\nmore = "codex"',
                          lanes='[lanes.codex.quota]\nwindow_minutes = 60\n'
                                'anchor = "2026-01-05T11:30:00Z"\nbudget_minutes = 50')
    queue = LoggingPueue(clock, {"agents": 1, "more": 1})
    queue.add(1, "Running", started=clock())
    gov = wired(root, clock, queue, config)
    gov.tick("run")
    clock.advance(minutes=15)
    [event] = gov.tick("run").idle
    assert event.quota_left_percent == 70


@pytest.mark.parametrize("mode,exit_code", [("run", 0), ("shadow", 0), ("run", 1)])
def test_loop_delivers_short_report_only_in_run(root, monkeypatch, mode, exit_code):
    config = CONFIG.replace('agents = "codex"', 'agents = "codex"\nother = "claude"')
    config += '\n[report]\nidle_minutes = 1\nhook = ["stub", "--file", "{path}"]\nhook_timeout_s = 7\n'
    if mode == "shadow":
        config += "every_minutes = 1\n"  # even periodic shadow reports must never call the hook
    (root / "trefoil.toml").write_text(config, encoding="utf-8")
    cli = Cli(root)
    cli.pueue.groups["other"] = {"status": "Running", "parallel_tasks": 1}
    calls = []

    def stub(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=exit_code, stdout="", stderr="stub failed")

    deliver = report.deliver
    monkeypatch.setattr(report, "deliver", lambda *args, **kw: deliver(*args, run=stub, **kw))
    code, out, err = cli("gov", mode, "--ticks", "6", "--interval", "30")
    assert code == (EXIT_PROBLEMS if exit_code else EXIT_OK), err
    assert cli.sleeps == [30] * 5
    assert out.count("idle: lane") == 2
    assert len(rows(root / ".trefoil/governor.jsonl")) == 2
    if mode == "shadow":
        assert not calls and not list(root.rglob("idle-*.md"))
        return
    [(argv, kwargs)] = calls
    assert argv[:2] == ["stub", "--file"] and kwargs["timeout"] == 7
    path = Path(argv[-1])
    assert "queue empty, refill needed" in path.read_text(encoding="utf-8")
    data = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert [entry["lane"] for entry in data["idle"]] == ["claude", "codex"]
    assert not (root / ".trefoil/report_state.json").exists()
    if exit_code:
        assert "stub failed" in out


def test_a_lane_with_an_empty_queue_is_reported_as_needing_a_refill(root, clock):
    config = write_config(root, lanes="[lanes.codex]\nmax_parallel = 2")
    queue = LoggingPueue(clock)  # nothing running, queued, stashed or paused
    gov = wired(root, clock, queue, config)
    assert not gov.tick("run").idle
    clock.advance(minutes=10, seconds=1)
    [event] = gov.tick("run").idle
    assert event.backlog == 0 and event.message == "lane codex idle 10 min, quota unknown, queue empty, refill needed"
    [row] = rows(gov.log_path)
    assert row["lane"] == "codex" and row["message"].endswith("queue empty, refill needed")
    # one stashed task is pending work: the lane is not asked to refill, however long it waits
    queue.add(1, "Stashed")
    later = wired(root, clock, queue, config)
    assert not later.tick("shadow").idle
    clock.advance(minutes=30)
    assert not later.tick("shadow").idle
