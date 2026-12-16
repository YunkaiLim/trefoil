"""Tasks that started without a governor release: the run loop's note, the agreement
report and doctor. A fake queue and a manual clock; nothing is started, stopped or paused."""

import json
from datetime import datetime, timedelta, timezone

from trefoil import agreement, unreleased
from trefoil.cli import EXIT_OK
from trefoil.executors.pueue import ExternalTask
from trefoil.wiring import read_decision_log

from test_cli_gov import CONFIG, Cli
from test_wiring import TIME_BOX, LoggingPueue, released_and_written_only, task_folder, wired, write_config

UTC = timezone.utc
GROUPS = {"agents": "codex"}
BRIEF = f"Fix the parser.\n{TIME_BOX}\n"


def t(minute, second=0):
    return datetime(2026, 1, 5, 12, minute, second, tzinfo=UTC)


def row(at, task=None, decision=None, *reasons, mode="run", taken=False, event=None):
    record = {"at": at.isoformat(), "mode": mode}
    if event:
        record["event"] = event
    if task is not None:
        record["task"] = task
    if decision:
        record.update(decision=decision, lane="codex", reasons=list(reasons), taken=taken)
    return record


def started(task_id, start, group="agents", label=None):
    return ExternalTask(task_id, group, "Running", start=start, label=label)


def rows(path, event=unreleased.EVENT):
    return [item for item in read_decision_log(path) if item.get("event") == event]


# -- the rule -------------------------------------------------------------------------------


def test_a_start_with_no_release_in_run_mode_time_is_found_and_a_released_one_is_not():
    log = [row(t(0), event="tick"), row(t(1), 1, "release", taken=True), row(t(2), 2, "hold", "max_parallel 1 reached")]
    tasks = [started(1, t(1, 5)), started(2, t(3), label="job-b"), started(3, t(4)), started(4, t(5), group="other")]
    found = unreleased.started_without_release(log, tasks, GROUPS)
    assert [item.task for item in found] == [2, 3]  # 1 was released, 4 is not in a governed group
    assert "the governor last said hold (max_parallel 1 reached)" in found[0].why
    assert "started outside the governor" in found[0].why
    assert found[1].why == unreleased.NEVER_SEEN and "pueue add --stashed" in found[1].why
    assert found[0].describe().startswith("task 2 (job-b) in group agents (lane codex) started at 2026-01-05T12:03:00")


def test_starts_before_the_governor_ran_in_run_mode_are_not_judged():
    shadow_only = [row(t(0), 1, "hold", "x", mode="shadow"), row(t(1), event="tick", mode="shadow")]
    assert unreleased.started_without_release(shadow_only, [started(1, t(2))], GROUPS) == ()
    log = [row(t(10), event="tick")]
    assert unreleased.started_without_release(log, [started(1, t(9)), started(2, t(10))], GROUPS) == ()
    assert [item.task for item in unreleased.started_without_release(log, [started(3, t(11))], GROUPS)] == [3]


def test_a_release_whose_call_failed_or_that_came_after_the_start_does_not_count():
    log = [row(t(0), event="tick"), row(t(1), 1, "release", taken=False), row(t(5), 2, "release", taken=True)]
    found = unreleased.started_without_release(log, [started(1, t(2)), started(2, t(3))], GROUPS)
    assert [item.task for item in found] == [1, 2]


def test_a_delayed_add_is_named_as_such_and_since_narrows_the_window():
    reason = "the queue enqueues it by itself at 2026-01-05 12:03 UTC (delayed when submitted)"
    log = [row(t(0), event="tick"), row(t(1), 1, "skip", reason)]
    tasks = [started(1, t(3)), started(2, t(4))]
    found = unreleased.started_without_release(log, tasks, GROUPS)
    assert found[0].why == unreleased.DELAYED
    assert [item.task for item in unreleased.started_without_release(log, tasks, GROUPS, since=t(3, 30))] == [2]


def test_unreadable_rows_are_skipped():
    log = [{"mode": "run"}, {"at": "not a time", "mode": "run", "task": 1, "decision": "release", "taken": True},
           "text", row(t(0), event="tick"), row(t(1), True, "release", taken=True)]
    assert [item.task for item in unreleased.started_without_release(log, [started(1, t(2))], GROUPS)] == [1]


# -- run mode: one note per task -----------------------------------------------------------


def test_run_mode_names_a_task_that_started_without_a_release_once(root, clock):
    write_config(root)
    queue = LoggingPueue(clock)
    queue.add(1, "Running", started=clock(), label="before")  # ran before the governor governed: not judged
    queue.add(2, folder=task_folder(root, "a", BRIEF, "medium"), root=root)
    gov = wired(root, clock, queue)
    first = gov.tick("run")
    assert first.released == (2,) and first.started_unreleased == ()
    queue.set(2, status="Running", started=clock())

    clock.advance(seconds=30)
    queue.add(3, "Running", started=clock(), label="helper-job")  # added without --stashed: the queue started it
    second = gov.tick("run")
    [item] = second.started_unreleased
    assert item.task == 3 and item.why == unreleased.NEVER_SEEN
    [note] = [note for note in second.notes if "without a governor release" in note]
    assert note.startswith("task 3 (helper-job) in group agents (lane codex) started at")

    clock.advance(seconds=30)
    third = gov.tick("run")
    assert third.started_unreleased == () and not any("without a governor release" in note for note in third.notes)
    [logged] = rows(gov.log_path)
    assert logged["task"] == 3 and logged["mode"] == "run" and logged["why"] == unreleased.NEVER_SEEN
    released_and_written_only(queue)  # the governor only says so: nothing is stopped, paused or stashed


def test_the_note_is_not_repeated_after_a_restart_and_shadow_mode_never_writes_it(root, clock):
    write_config(root)
    queue = LoggingPueue(clock)
    gov = wired(root, clock, queue)
    gov.tick("run")
    clock.advance(seconds=30)
    queue.add(3, "Running", started=clock())
    assert len(gov.tick("run").started_unreleased) == 1

    clock.advance(seconds=30)
    again = wired(root, clock, queue)  # a new governor process over the same state directory
    assert again.tick("run").started_unreleased == ()
    queue.add(4, "Running", started=clock())
    clock.advance(seconds=30)
    assert again.tick("shadow").started_unreleased == ()
    assert [item["task"] for item in rows(again.log_path)] == [3]
    assert [item.task for item in again.tick("run").started_unreleased] == [4]


def test_a_task_the_governor_held_and_someone_started_says_what_the_governor_said(root, clock):
    write_config(root, lanes="[lanes.codex]\nmax_parallel = 1\n")
    queue = LoggingPueue(clock)
    queue.add(1, "Running", started=clock())
    queue.add(2, folder=task_folder(root, "a", BRIEF, "medium"), root=root)
    gov = wired(root, clock, queue)
    assert gov.tick("run").decision(2).action == "hold"
    clock.advance(seconds=30)
    queue.set(2, status="Running", started=clock())  # started by hand, past the cap
    [item] = gov.tick("run").started_unreleased
    assert item.task == 2 and item.why.startswith("the governor last said hold (") and "max_parallel 1 reached" in item.why


def test_a_resumed_task_and_a_released_one_are_never_named(root, clock):
    write_config(root, extra="[governor]\npaused_by_governor = [1]\n")
    queue = LoggingPueue(clock)
    gov = wired(root, clock, queue)
    gov.tick("run")
    clock.advance(seconds=30)
    queue.add(1, "Paused", started=clock() - timedelta(minutes=5))
    queue.add(2, folder=task_folder(root, "a", BRIEF, "medium"), root=root)
    result = gov.tick("run")
    assert set(result.released) == {1} or set(result.released) == {1, 2}
    for task_id in result.released:
        queue.set(task_id, status="Running", started=queue.tasks[task_id]["started"] or clock())
    clock.advance(seconds=30)
    later = gov.tick("run")
    for task_id in later.released:
        queue.set(task_id, status="Running", started=clock())
    clock.advance(seconds=30)
    # task 1 started before run mode began and was resumed by the governor; task 2 was released
    assert gov.tick("run").started_unreleased == () and rows(gov.log_path) == []


# -- the agreement report and doctor ------------------------------------------------------


def test_the_agreement_report_lists_them_apart_from_the_percentage():
    log = [row(t(0), event="tick"), row(t(1), 1, "release", taken=True)]
    tasks = [started(1, t(1, 5)), started(2, t(3), label="job-b")]
    report = agreement.compare(log, tasks, GROUPS, t(30))
    assert [item.task for item in report.started_without_release] == [2]
    assert report.percent is None  # no shadow rows: the comparison itself has nothing to judge
    text = agreement.render(report)
    assert "Started without release (the governor was in run mode and did not release these):" in text
    assert "  - task 2 (job-b) in group agents (lane codex) started at 2026-01-05T12:03:00" in text
    assert report.to_dict()["started_without_release"][0]["task"] == 2
    clean = agreement.compare(log, tasks[:1], GROUPS, t(30))
    assert clean.started_without_release == () and "Started without release" not in agreement.render(clean)


def test_doctor_flags_them_and_says_none_when_there_is_none(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    cli = Cli(root)
    code, out, _ = cli("doctor")
    assert code == EXIT_OK and "Governor (governed groups: agents)" in out and "started without release: none" in out

    state = root / ".trefoil"
    state.mkdir(exist_ok=True)
    (state / "governor.jsonl").write_text(json.dumps(row(cli.clock() - timedelta(minutes=10), event="tick")) + "\n",
                                          encoding="utf-8")
    cli.pueue.add(7, "Running", started=cli.clock() - timedelta(minutes=5), label="helper-job")
    code, out, _ = cli("doctor")
    assert code == EXIT_OK
    assert "WARNING: started without release (add into governed groups with `pueue add --stashed`):" in out
    assert "- task 7 (helper-job) in group agents (lane codex)" in out
    report = json.loads(cli("doctor", "--json")[1])
    assert report["governor"]["groups"] == ["agents"]
    assert report["governor"]["started_without_release"][0]["task"] == 7
    assert {call[0] for call in cli.pueue.calls} == {"status"}  # doctor only reads


def test_doctor_counts_the_external_queue_and_labels_its_own_jobs_apart(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    cli = Cli(root)
    code, out, _ = cli("doctor")
    assert code == EXIT_OK and "external queue, governed groups: no tasks" in out
    assert "Own jobs: empty (Trefoil's own queue, `trefoil run`)" in out and "Queue:    empty" not in out
    cli.pueue.add(7, "Running", started=cli.clock() - timedelta(minutes=5))
    cli.pueue.add(8, "Stashed")
    cli.pueue.add(9, "Stashed")
    code, out, _ = cli("doctor")
    assert "external queue, governed groups: 1 Running, 2 Stashed" in out
    assert json.loads(cli("doctor", "--json")[1])["governor"]["external_queue"] == {"Running": 1, "Stashed": 2}


def test_doctor_without_governed_groups_never_calls_the_queue_and_survives_a_dead_one(root):
    (root / "trefoil.toml").write_text("[lanes.codex]\n", encoding="utf-8")
    cli = Cli(root)
    code, out, _ = cli("doctor")
    assert code == EXIT_OK and "Governor" not in out and cli.pueue.calls == []

    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")

    def missing(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    cli.pueue = missing
    code, out, _ = cli("doctor")
    assert code == EXIT_OK and "could not read the external queue: pueue not found" in out
