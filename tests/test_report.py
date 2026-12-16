import json
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from trefoil.config import config_from_dict
from trefoil.quota import QuotaState
from trefoil.report import (
    IdleLane,
    IdleWatchdog,
    Report,
    ReportError,
    ReportSettings,
    TaskSummary,
    append_ops_log,
    build_report,
    deliver,
    idle_lanes,
    load_settings,
    report_path,
    report_since,
    split_command,
)

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=timezone.utc)


def quota(lane, used, budget=300.0, resets_in=120.0):
    end = NOW + timedelta(minutes=resets_in)
    return QuotaState(lane=lane, window_start=end - timedelta(hours=5), window_end=end, budget_minutes=budget,
                      used_minutes=used, backfill_minutes=30.0)


def ago(minutes):
    return NOW - timedelta(minutes=minutes)


def iso(moment):
    return moment.isoformat()


def test_report_lists_finished_held_failed_since_last_report():
    tasks = [
        {"id": 1, "lane": "alpha", "state": "done", "label": "old work", "finished_at": iso(ago(300))},
        {"id": 2, "lane": "alpha", "state": "done", "label": "new work", "finished_at": iso(ago(30))},
        {"id": 3, "lane": "beta", "state": "failed", "finished_at": iso(ago(20))},
        {"id": 4, "lane": "beta", "state": "stashed", "label": "waits"},
        {"id": 5, "lane": "beta", "state": "queued"},
        {"id": 6, "lane": "alpha", "state": "running", "started_at": iso(ago(5))},
    ]
    rows = [
        {"time": iso(ago(25)), "task": "3", "lane": "beta", "decision": "failed", "class": "lock-timeout"},
        {"time": iso(ago(10)), "task": "4", "lane": "beta", "decision": "hold", "reasons": ["gpu-heavy limit reached (1/1 running)"]},
    ]
    report = build_report(rows, tasks, {}, [], NOW, since=ago(60))
    data = report.to_dict()
    assert [t["id"] for t in data["finished"]] == ["2"]
    assert [t["id"] for t in data["failed"]] == ["3"]
    assert data["failed_by_class"] == {"lock-timeout": ["3"]}
    assert [(t["id"], t["reasons"]) for t in data["held"]] == [("4", ["gpu-heavy limit reached (1/1 running)"])]
    assert data["queued"] == 1
    assert data["running"] == {"alpha": 1}
    text = report.markdown
    assert "## Finished (1)" in text and "2 [alpha] new work" in text
    assert "## Held (1)" in text and "4 [beta] waits: gpu-heavy limit reached (1/1 running)" in text
    assert "- lock-timeout: 3 [beta]" in text
    assert "old work" not in text


def test_report_reads_log_only_events_and_unknown_failure_class():
    rows = [
        {"at": iso(ago(30)), "task_id": 9, "lane": "alpha", "action": "finished", "label": "from the log"},
        {"ts": iso(ago(20)), "id": 10, "lane": "alpha", "event": "failed"},
        {"time": iso(ago(15)), "task": 11, "lane": "beta", "decision": "hold", "reason": "account cap reached"},
        {"time": "not a time", "task": 12, "decision": "hold"},
        {"task": 13, "decision": "hold"},
    ]
    data = build_report(rows, [], {}, [], NOW).to_dict()
    assert [t["id"] for t in data["finished"]] == ["9"]
    assert data["failed_by_class"] == {"unknown": ["10"]}
    assert data["held"][0]["reasons"] == ["account cap reached"]
    assert data["notes"] == ["2 decision-log row(s) skipped: no readable time or decision"]


def test_report_quota_table_and_full_power_suggestion():
    states = {"alpha": quota("alpha", used=90, resets_in=40), "beta": quota("beta", used=250, resets_in=40)}
    report = build_report([], [], states, ["keep the queue short"], NOW)
    data = report.to_dict()
    assert data["quota"][0]["lane"] == "alpha" and data["quota"][0]["left_percent"] == 70.0
    assert data["quota"][0]["resets_at"] == iso(NOW + timedelta(minutes=40))
    assert data["suggestions"][0] == "keep the queue short"
    assert ("lane alpha: window resets in 40 min with 70% unused; consider full power (needs your confirmation)"
            in data["suggestions"])
    assert not any("lane beta: window" in text for text in data["suggestions"])  # only 17% unused
    assert "| alpha | 210 min (70%) | 300 min |" in report.markdown


def test_suggestion_objects_with_a_message_are_accepted_and_deduplicated():
    note = SimpleNamespace(lane="alpha", message="route eligible work to alpha")
    data = build_report([], [], {}, [note, "route eligible work to alpha", "  "], NOW).to_dict()
    assert data["suggestions"] == ["route eligible work to alpha"]


def test_far_reset_or_small_unused_gives_no_full_power_suggestion():
    settings = ReportSettings(suggest_reset_minutes=30, suggest_unused_percent=50)
    states = {"alpha": quota("alpha", used=10, resets_in=45)}
    data = build_report([], [], states, [], NOW, settings=settings).to_dict()
    assert not any("full power" in text for text in data["suggestions"])


def test_idle_lane_needs_free_slot_quota_left_and_nothing_running():
    tasks = [
        TaskSummary("1", "alpha", "done", finished_at=ago(25)),
        TaskSummary("2", "beta", "running", started_at=ago(60)),
        TaskSummary("3", "gamma", "done", finished_at=ago(40)),
        TaskSummary("4", "delta", "done", finished_at=ago(3)),
    ]
    states = {
        "alpha": quota("alpha", used=60),
        "beta": quota("beta", used=0),
        "gamma": quota("gamma", used=300),  # exhausted: waiting for the reset is right
        "delta": quota("delta", used=0),
    }
    data = build_report([], tasks, states, [], NOW).to_dict()
    assert [lane["lane"] for lane in data["idle"]] == ["alpha"]  # delta idle only 3 min
    assert data["idle"][0]["message"] == "lane alpha idle 25 min, 80% quota left, queue empty, refill needed"
    assert any(text.startswith("lane alpha has been idle for 25 min and nothing is queued") for text in data["suggestions"])


def test_idle_lane_with_held_backlog_and_disabled_lane():
    config = config_from_dict({"lanes": {"off": {"adapter": "fake", "enabled": False}}}, root=".")
    tasks = [TaskSummary("1", "alpha", "held", reasons=("lock engine is held",)),
             TaskSummary("2", "alpha", "done", finished_at=ago(30))]
    lanes = idle_lanes(tasks, {}, NOW, config=config, lanes=["alpha", "off"])
    assert [(lane.lane, lane.backlog, lane.quota_left_percent) for lane in lanes] == [("alpha", 1, None)]
    assert lanes[0].message == "lane alpha idle 30 min, quota unknown, 1 waiting"


def test_scheduled_tasks_are_no_backlog_and_no_hold(tmp_path):
    """Issue 49: a delayed copy (the queue enqueues it by itself) is counted apart from held tasks."""
    soon, later = NOW + timedelta(hours=3), NOW + timedelta(days=2)
    tasks = [TaskSummary("1", "alpha", "scheduled", scheduled_at=later),
             TaskSummary.from_mapping({"id": "2", "lane": "alpha", "state": "scheduled", "scheduled_at": iso(soon)}),
             TaskSummary("3", "alpha", "done", finished_at=ago(30))]
    (lane,) = idle_lanes(tasks, {}, NOW, lanes=["alpha"])
    assert (lane.backlog, lane.scheduled, lane.next_scheduled) == (0, 2, soon)
    assert lane.message == "lane alpha idle 30 min, quota unknown, nothing ready to run, 2 scheduled (next at 2026-03-02 15:00 UTC)"
    rows = [{"at": iso(ago(5)), "mode": "shadow", "task": 1, "lane": "alpha", "decision": "skip",
             "reasons": ["the queue enqueues it by itself at 2026-03-04 12:00 UTC (delayed when submitted)"]}]
    report = build_report(rows, tasks, {}, [], NOW, settings=ReportSettings(idle_minutes=10), lanes=["alpha"])
    data = report.to_dict()
    assert data["held"] == [] and [item["id"] for item in data["scheduled"]] == ["2", "1"]
    assert data["lanes"]["alpha"]["scheduled"] == 2 and data["lanes"]["alpha"]["held"] == 0
    assert data["suggestions"] == ["lane alpha has been idle for 30 min with nothing ready to run: 2 scheduled (next at "
                                   "2026-03-02 15:00 UTC), enqueued by the queue itself; queue its next job if it should "
                                   "not wait"]
    watchdog = IdleWatchdog(10)
    (event,) = watchdog.check([lane], NOW)
    assert event.message.endswith("nothing ready to run, 2 scheduled (next at 2026-03-02 15:00 UTC)")


def test_idle_counts_from_last_report_when_no_activity_is_on_record():
    lanes = idle_lanes([], {"alpha": quota("alpha", used=0)}, NOW, since=ago(15))
    assert lanes[0].idle_minutes == pytest.approx(15)
    assert lanes[0].last_active is None
    lanes = idle_lanes([], {"alpha": quota("alpha", used=0)}, NOW)
    assert lanes[0].idle_minutes is None and "no activity on record" in lanes[0].message


def test_release_rows_count_as_activity():
    rows = [{"time": iso(ago(4)), "task": "7", "lane": "alpha", "decision": "release"}]
    lanes = idle_lanes([], {"alpha": quota("alpha", used=0)}, NOW, decision_log_rows=rows)
    assert lanes[0].idle_minutes == pytest.approx(4)


def test_governor_rows_are_read_and_shadow_releases_are_not_activity():
    rows = [
        {"at": iso(ago(3)), "mode": "shadow", "task": 21, "decision": "release", "lane": "alpha", "reasons": [],
         "taken": False},
        {"at": iso(ago(2)), "mode": "run", "task": 22, "decision": "hold", "lane": "alpha",
         "reasons": ["free RAM 900 MB is below the 2000 MB minimum"], "taken": False, "label": "bake"},
        {"at": iso(ago(1)), "mode": "run", "event": "error", "detail": "queue did not answer"},
    ]
    states = {"alpha": quota("alpha", used=0)}
    lanes = idle_lanes([TaskSummary("20", "alpha", "done", finished_at=ago(30))], states, NOW, decision_log_rows=rows)
    assert lanes[0].idle_minutes == pytest.approx(30)
    data = build_report(rows, [], states, [], NOW).to_dict()
    assert data["held"] == [{"id": "22", "lane": "alpha", "state": "held", "label": "bake", "started_at": None,
                             "finished_at": None, "failure_class": None,
                             "reasons": ["free RAM 900 MB is below the 2000 MB minimum"]}]
    assert data["notes"] == []


def test_watchdog_emits_one_event_per_idle_episode():
    """Job A finished, nothing queued, 80% quota left: one event after 10 minutes, not one per tick."""
    dog = IdleWatchdog(idle_minutes=10)
    tasks = [TaskSummary("A", "alpha", "done", finished_at=NOW)]
    states = {"alpha": quota("alpha", used=60)}
    events = []
    for minute in range(0, 31):
        events += dog.observe(tasks, states, NOW + timedelta(minutes=minute))
    assert len(events) == 1
    event = events[0]
    assert event.at == NOW + timedelta(minutes=11)
    assert event.message == "lane alpha idle 11 min, 80% quota left, queue empty, refill needed"
    assert event.line.endswith(event.message) and event.line.startswith("2026-03-02T12:11:00")

    # B runs, then finishes: a new episode, one more event.
    running = [TaskSummary("B", "alpha", "running", started_at=NOW + timedelta(minutes=31))]
    assert dog.observe(running, states, NOW + timedelta(minutes=32)) == ()
    finished = [TaskSummary("B", "alpha", "done", started_at=NOW + timedelta(minutes=31),
                            finished_at=NOW + timedelta(minutes=40))]
    later = [dog.observe(finished, states, NOW + timedelta(minutes=m)) for m in range(41, 70)]
    assert sum(len(batch) for batch in later) == 1


def test_watchdog_uses_first_sight_when_no_activity_is_known():
    dog = IdleWatchdog(idle_minutes=10)
    lane = IdleLane("alpha", None, None, 100.0, 0)
    assert dog.check([lane], NOW) == ()
    assert dog.check([lane], NOW + timedelta(minutes=10)) == ()
    assert len(dog.check([lane], NOW + timedelta(minutes=11))) == 1
    assert dog.check([lane], NOW + timedelta(minutes=12)) == ()
    assert dog.check([], NOW + timedelta(minutes=13)) == ()  # episode over
    assert dog.check([lane], NOW + timedelta(minutes=14)) == ()
    assert len(dog.check([lane], NOW + timedelta(minutes=25))) == 1


def test_watchdog_rejects_bad_threshold():
    with pytest.raises(ValueError):
        IdleWatchdog(idle_minutes=-1)


def test_ops_log_appends_lines(tmp_path):
    dog = IdleWatchdog(idle_minutes=0)
    events = dog.check([IdleLane("alpha", 5.0, NOW - timedelta(minutes=5), 50.0, 0)], NOW)
    log = tmp_path / "ops" / "ops.log"
    assert append_ops_log(log, events) == 1
    assert append_ops_log(log, ()) == 0
    assert log.read_text(encoding="utf-8").splitlines() == [events[0].line]


def test_bad_task_summaries_list_every_problem():
    with pytest.raises(ReportError) as info:
        build_report([], [{"lane": 3, "state": "flying"}, {"id": 2, "state": "done", "finished_at": "yesterday"}], {}, [], NOW)
    problems = " | ".join(info.value.problems)
    assert "task needs an id" in problems
    assert "state must be one of" in problems
    assert "finished_at must be an ISO-8601 time" in problems


def test_naive_now_is_refused():
    with pytest.raises(ValueError):
        build_report([], [], {}, [], datetime(2026, 1, 1))


def test_settings_validation_lists_every_problem(tmp_path):
    with pytest.raises(ReportError) as info:
        ReportSettings.from_table({"idle_minutes": -1, "suggest_unused_percent": 150, "hook": [], "colour": "red",
                                   "hook_timeout_s": 0, "dir": ""})
    assert len(info.value.problems) == 6
    settings = ReportSettings.from_table({"hook": 'notify --title "Trefoil report" {path}', "idle_minutes": 5})
    assert settings.hook == ("notify", "--title", "Trefoil report", "{path}")
    assert settings.idle_minutes == 5.0
    (tmp_path / "trefoil.toml").write_text("[report]\nidle_minutes = 20\n", encoding="utf-8")
    assert load_settings(tmp_path).idle_minutes == 20.0
    assert load_settings(tmp_path / "missing") == ReportSettings()


def test_split_command_keeps_backslashes():
    assert split_command(r'"C:\Tools\notify me.exe" --file {path}') == [r"C:\Tools\notify me.exe", "--file", "{path}"]


class FakeRun:
    def __init__(self, returncode=0, stderr="", raises=None):
        self.calls = []
        self.returncode = returncode
        self.stderr = stderr
        self.raises = raises

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.returncode, stdout="", stderr=self.stderr)


def sample_report():
    return build_report([], [TaskSummary("1", "alpha", "done", finished_at=NOW)], {}, [], NOW)


def test_deliver_writes_markdown_and_json_and_runs_hook(tmp_path):
    report = sample_report()
    path = report_path(tmp_path / "reports", NOW)
    assert path.name == "report-20260302T120000Z.md"
    run = FakeRun()
    delivery = deliver(report, ["notify", "--file={path}"], run, path=path)
    assert delivery.ok and delivery.returncode == 0 and delivery.note == ""
    assert path.read_text(encoding="utf-8") == report.markdown
    assert json.loads(delivery.json_path.read_text(encoding="utf-8"))["finished"][0]["id"] == "1"
    argv, kwargs = run.calls[0]
    assert argv == ["notify", f"--file={path}"]
    assert kwargs["check"] is False and kwargs["capture_output"] is True and "shell" not in kwargs


def test_deliver_appends_path_when_no_placeholder_and_reports_failures(tmp_path):
    report = sample_report()
    run = FakeRun(returncode=2, stderr="mailbox full\n")
    delivery = deliver(report, "notify --quiet", run, path=tmp_path / "r.md")
    assert run.calls[0][0] == ["notify", "--quiet", str(tmp_path / "r.md")]
    assert not delivery.ok and delivery.note == "report hook exited with code 2: mailbox full"

    missing = deliver(report, ["nothing-here"], FakeRun(raises=FileNotFoundError()), path=tmp_path / "r.md")
    assert missing.note == "report hook not found: nothing-here" and not missing.ok
    slow = deliver(report, ["slow"], FakeRun(raises=subprocess.TimeoutExpired("slow", 5)), path=tmp_path / "r.md", timeout_s=5)
    assert slow.note == "report hook did not finish within 5 s"


def test_deliver_without_hook_only_writes(tmp_path):
    run = FakeRun()
    delivery = deliver(sample_report(), None, run, path=tmp_path / "r.md")
    assert delivery.ok and delivery.command == () and run.calls == []
    assert (tmp_path / "r.json").is_file()


def test_report_is_json_safe_and_empty_report_says_none():
    report = build_report([], [], {}, [], NOW)
    assert isinstance(report, Report)
    json.dumps(report.to_dict())
    assert report.markdown.count("- none") == 4
    assert "Everything on record." in report.markdown


# -- a bounded report: first window, capped lists, counts per lane (first shadow run, F5) --------


def test_the_first_report_covers_the_first_window_and_later_ones_start_at_the_last():
    day = timedelta(hours=24)
    assert report_since(NOW, None) == NOW - day  # nothing on record: the last 24 h, not weeks of history
    assert report_since(NOW, ago(60)) == ago(60)
    assert report_since(NOW, NOW - timedelta(days=30), first=True) == NOW - day  # a loop's first report
    assert report_since(NOW, ago(60), first=True) == ago(60)  # never back past the previous report
    assert report_since(NOW, None, ReportSettings(first_window_hours=6)) == NOW - timedelta(hours=6)
    assert report_since(NOW, None, ReportSettings(first_window_hours=0)) is None  # everything on record
    old = [{"id": n, "lane": "alpha", "state": "done", "label": f"old {n}", "finished_at": iso(NOW - timedelta(days=20))}
           for n in range(1, 41)]
    recent = [{"id": 99, "lane": "alpha", "state": "done", "label": "recent", "finished_at": iso(ago(30))}]
    report = build_report([], old + recent, {}, [], NOW, since=report_since(NOW, None))
    assert [task["id"] for task in report.to_dict()["finished"]] == ["99"]
    assert "## Finished (1)" in report.markdown and "Since 2026-03-01 12:00 UTC." in report.markdown


def test_long_lists_are_capped_with_and_n_more():
    finished = [{"id": n, "lane": "alpha", "state": "done", "finished_at": iso(ago(200 - n))} for n in range(1, 46)]
    failed = [{"id": 100 + n, "lane": "alpha", "state": "failed", "finished_at": iso(ago(5))} for n in range(1, 41)]
    held = [TaskSummary(str(200 + n), "beta", "stashed", reasons=("lane beta max_parallel 2 reached",)) for n in range(1, 36)]
    report = build_report([], [*finished, *failed, *held], {}, [], NOW, since=ago(300))
    text = report.markdown
    finished_lines = text.split("## Finished (45)\n")[1].split("\n\n")[0].splitlines()
    assert len(finished_lines) == 31 and finished_lines[-1] == "- and 15 more (every one is in the JSON report)"
    assert finished_lines[0].startswith("- 45 [alpha]")  # newest first
    assert "## Held (35)" in text and "- and 5 more (every one is in the JSON report)" in text
    failed_line = next(line for line in text.splitlines() if line.startswith("- unknown: "))
    assert failed_line.startswith("- unknown: 101 [alpha], 102 [alpha]") and failed_line.endswith("130 [alpha] and 10 more")
    assert failed_line.count("[alpha]") == 30
    assert len(report.to_dict()["finished"]) == 45 and len(report.to_dict()["held"]) == 35  # the JSON keeps all
    uncapped = build_report([], finished, {}, [], NOW, since=ago(300), settings=ReportSettings(list_limit=0)).markdown
    assert "more (every one is in the JSON report)" not in uncapped


def test_running_paused_held_and_stashed_are_counted_separately_per_lane():
    tasks = ([{"id": n, "lane": "codex", "state": "running", "started_at": iso(ago(30))} for n in (1, 2, 3)]
             + [{"id": n, "lane": "codex", "state": "paused"} for n in (4, 5, 6)]
             + [{"id": n, "lane": "codex", "state": "stashed"} for n in range(7, 18)]
             + [{"id": 18, "lane": "codex", "state": "queued"}, {"id": 19, "lane": "writers", "state": "running"}])
    rows = ([{"time": iso(ago(2)), "task": n, "lane": "codex", "decision": "hold", "reasons": ["lane codex max_parallel 3 reached"]}
             for n in (4, *range(7, 11))]
            + [{"time": iso(ago(2)), "task": n, "lane": "codex", "decision": "skip", "reasons": ["refused by a guard: x"]}
               for n in range(11, 16)])
    report = build_report(rows, tasks, {}, [], NOW, since=ago(60), lanes=["codex", "writers", "idle"])
    data = report.to_dict()
    assert data["lanes"] == {
        "codex": {"running": 3, "paused": 3, "held": 9, "stashed": 2, "queued": 1, "scheduled": 0},
        "idle": {"running": 0, "paused": 0, "held": 0, "stashed": 0, "queued": 0, "scheduled": 0},
        "writers": {"running": 1, "paused": 0, "held": 0, "stashed": 0, "queued": 0, "scheduled": 0},
    }
    assert data["running"] == {"codex": 3, "writers": 1} and data["queued"] == 1
    text = report.markdown
    assert "| lane | running | paused | held | stashed | queued |" in text
    assert "| codex | 3 | 3 | 9 | 2 | 1 |" in text and "| all | 4 | 3 | 9 | 2 | 1 |" in text
    assert "## Held (10)" in text and "- 4 [codex] (paused): lane codex max_parallel 3 reached" in text
    assert "No unfinished tasks in the queue." in build_report([], [], {}, [], NOW).markdown


def test_report_window_and_list_settings_are_validated():
    with pytest.raises(ReportError) as info:
        ReportSettings.from_table({"first_window_hours": -1, "list_limit": 2.5})
    assert info.value.problems == ["[report] first_window_hours must be a number of 0 or more",
                                   "[report] list_limit must be a whole number of 0 or more"]
    settings = ReportSettings.from_table({"first_window_hours": 12, "list_limit": 0})
    assert (settings.first_window_hours, settings.list_limit) == (12.0, 0)
    assert (ReportSettings().first_window_hours, ReportSettings().list_limit) == (24.0, 30)
