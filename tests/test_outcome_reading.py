"""D76 (issues 41 and 46): a run's files are read only inside its own time window, retries
that share a task folder are linked, a wrapper's exit codes map to failure kinds, a done
marker that says partial is ``partial``, and pauses of governed tasks are logged once with
how long they lasted. Everything runs against a fake queue with file times set by hand;
nothing is started, paused, resumed, killed or restarted by the governor."""

import os
from datetime import timedelta
from types import SimpleNamespace

import pytest

from trefoil import failures, routing
from trefoil.config import ConfigError
from trefoil.executors.pueue import ExternalTask
from trefoil.governor import HOLD, load_governor_settings
from trefoil.governor import profile as profile_task
from trefoil.report import ReportSettings
from trefoil.timeutil import to_iso
from trefoil.wiring import FinishedTasks, compose_report, read_decision_log

from test_owner_words import brief as owner_brief
from test_wiring import TIME_BOX, LoggingPueue, task_folder, wired, write_config

FILES = '[governor]\nanswer_files = ["DONE.txt", "REPORT.md", "NEEDS_LEAD.md"]\n'
CODES = 'exit_codes = { 10 = "blocked", 20 = "quota" }\n'
FORBIDDEN = {"kill", "pause", "restart", "remove", "reset", "clean", "send"}


@pytest.fixture
def pueue(clock):
    return LoggingPueue(clock)


def stamp(path, moment, text=None):
    """Write ``text`` (when given) and give the file the time ``moment``."""
    if text is not None:
        path.write_text(text, encoding="utf-8")
    os.utime(path, (moment.timestamp(), moment.timestamp()))
    return path


def run(task_id, start, end, *, result="Success", code=None, label="job", folder="job", root=None):
    return ExternalTask(task_id, "agents", "Done", command=f"python agent.py --task-dir work/{folder}",
                        path=str(root), label=label, start=start, end=end, result=result, exit_code=code)


def handler(config, tasks):
    settings = load_governor_settings(config)
    finished = FinishedTasks(config, SimpleNamespace(), settings)
    finished.tasks = lambda: tasks
    return finished, settings


def outcome_rows(root):
    return [row for row in read_decision_log(root / ".trefoil" / "governor.jsonl") if row.get("event") == "outcome"]


# -- the run's own time window (issue 41, item 1) ------------------------------------------------------


def test_an_answer_file_counts_only_inside_its_runs_window(root, clock):
    config = write_config(root, extra=FILES)
    folder = root / "work" / task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    start, end = clock(), clock() + timedelta(hours=1)
    task = run(1, start, end, root=root)
    finished, settings = handler(config, [task])
    profile = profile_task(task, config, settings)
    report = folder / "REPORT.md"
    for moment, counted in ((end + timedelta(minutes=10), False), (end + timedelta(seconds=60), True),
                            (start - timedelta(seconds=60), True), (start - timedelta(minutes=10), False)):
        stamp(report, moment, "done: the parser is fixed\n")
        assert (finished.answer(task, profile) != "") is counted, moment


def test_a_later_retrys_files_are_not_the_earlier_runs_answer(root, clock):
    """Three queue tasks on one folder: quota at 1 h, quota at 3 h, done at 5 h. The done files
    of the third are never the answer of the first two."""
    config = write_config(root, extra=FILES + CODES)
    folder = root / "work" / task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    t0 = clock()
    tasks = [run(1, t0, t0 + timedelta(hours=1), result="Failed", code=20, root=root),
             run(2, t0 + timedelta(hours=2), t0 + timedelta(hours=3), result="Failed", code=20, root=root),
             run(3, t0 + timedelta(hours=4), t0 + timedelta(hours=5), root=root)]
    for name in ("DONE.txt", "REPORT.md"):
        stamp(folder / name, t0 + timedelta(hours=5) - timedelta(minutes=1), "done: the parser is fixed and delivered\n")
    finished, settings = handler(config, tasks)
    kinds = {}
    for task in tasks:
        failure, answer, notes = finished.classify(task, profile_task(task, config, settings))
        kinds[task.id] = (failure.kind, answer)
    assert kinds[1] == ("quota", "") and kinds[2] == ("quota", "")
    assert kinds[3][0] == "ok" and "delivered" in kinds[3][1]


def test_grace_never_reaches_into_a_neighbouring_run(root, clock):
    """A retry started 30 s after the run before it ended: the earlier run's report, written
    just before it ended, is inside the grace but belongs to that run, not to the retry."""
    config = write_config(root, extra=FILES)
    folder = root / "work" / task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    t0 = clock()
    first = run(1, t0, t0 + timedelta(hours=1), result="Failed", code=1, root=root)
    retry = run(2, t0 + timedelta(hours=1, seconds=30), t0 + timedelta(hours=2), result="Failed", code=1, root=root)
    stamp(folder / "NEEDS_LEAD.md", t0 + timedelta(minutes=59), "blocked: the input file is missing\n")
    finished, settings = handler(config, [first, retry])
    assert finished.classify(first, profile_task(first, config, settings))[0].kind == "blocked"
    assert finished.classify(retry, profile_task(retry, config, settings))[0].kind == "unknown"


def test_a_later_retrys_needs_lead_is_not_the_earlier_runs_blocker(root, clock):
    config = write_config(root, extra=FILES)
    folder = root / "work" / task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    t0 = clock()
    first = run(1, t0, t0 + timedelta(hours=1), root=root)
    retry = run(2, t0 + timedelta(hours=2), t0 + timedelta(hours=3), root=root)
    needs = stamp(folder / "NEEDS_LEAD.md", t0 + timedelta(hours=2, minutes=30), "blocked: the engine lock is held\n")
    finished, settings = handler(config, [first, retry])
    profile = profile_task(first, config, settings)
    assert finished.blocker(first, profile) == ""
    assert finished.classify(first, profile)[0].kind == "ok"
    assert finished.classify(retry, profile_task(retry, config, settings))[0].kind == "blocked"
    stamp(needs, t0 + timedelta(minutes=30))  # written in the first run after all
    assert finished.classify(first, profile)[0].kind == "blocked"


def test_a_later_retrys_preflight_is_not_the_earlier_runs_verdict(root, clock):
    config = write_config(root, extra=FILES + '\n[seats]\nexecutor = "codex"\n')
    folder = root / "work" / task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    t0 = clock()
    first = run(1, t0, t0 + timedelta(hours=1), root=root)
    retry = run(2, t0 + timedelta(hours=2), t0 + timedelta(hours=3), root=root)
    stamp(folder / "PREFLIGHT.md", t0 + timedelta(hours=2, minutes=1),
          "# Preflight\n## Understood\nx\n## Risks\n- none\n## Missing\n- the input file\n## Plan\n1. wait\n"
          "## Verdict\nblocked: the input file is missing\n")
    finished, settings = handler(config, [first, retry])
    assert finished.classify(first, profile_task(first, config, settings))[0].kind == "ok"
    assert finished.classify(retry, profile_task(retry, config, settings))[0].kind == "blocked"


def test_a_later_retrys_request_check_is_not_the_earlier_runs_review(root, clock):
    # request_screen set: it holds every brief, sealed or not (an unset key notes until the first seal, D74)
    config = write_config(root, extra=FILES + 'request_screen = "hold"\n')
    folder = root / "work" / task_folder(root, "job", owner_brief(), "low")
    t0 = clock()
    first = run(1, t0, t0 + timedelta(hours=1), root=root)
    retry = run(2, t0 + timedelta(hours=2), t0 + timedelta(hours=3), root=root)
    stamp(folder / "REPORT.md", t0 + timedelta(minutes=50), "Retries added.\nRequest check: met - both retries.\n")
    check = stamp(folder / "REQUEST_CHECK.md", t0 + timedelta(hours=2, minutes=5),
                  "Request check: not met - the error is not shown.\n")
    finished, settings = handler(config, [first, retry])
    profile = profile_task(first, config, settings)
    answer = finished.answer(first, profile)
    assert finished.screen(first, profile, answer, []) == ""  # the seat's own "met" stands
    stamp(check, t0 + timedelta(minutes=55))  # a reviewer of the first run says otherwise
    assert finished.screen(first, profile, answer, []).startswith("Request check: not met")


# -- retries linked (issue 41, item 2) ----------------------------------------------------------------


def test_retries_of_one_folder_are_linked_and_the_failed_ones_are_superseded(root, clock, pueue):
    config = write_config(root, extra=FILES + CODES)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")  # first run of the mode: nothing finished yet
    name = task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    folder = root / "work" / name
    seen = {}
    for task_id, code in ((1, 20), (2, 20), (3, 0)):
        pueue.add(task_id, "Running", folder=name, label="job", started=clock(), root=root)
        gov.tick("run")
        clock.advance(minutes=50)
        if code == 0:
            for item in ("DONE.txt", "REPORT.md"):
                stamp(folder / item, clock(), "done: the parser is fixed\n")
        pueue.logs[task_id] = "working\nusage limit reached; resets in 3h\n" if code else "working\nall tests pass\n"
        pueue.finish(task_id, {"Failed": code} if code else "Success")
        clock.advance(minutes=1)
        [outcome] = gov.tick("run").outcomes
        seen[task_id] = outcome
        clock.advance(minutes=30)
    assert [seen[key].failure_class for key in (1, 2, 3)] == ["quota", "quota", "ok"]
    assert "exit code 20, mapped to quota" in seen[1].evidence
    assert "retry of task 1 (quota)" in seen[2].notes
    assert "retry of task 1 (quota) and task 2 (quota)" in seen[3].notes

    # what `gov explain` sees for the first run: a fresh governor that reads the decision log
    explain = wired(root, clock, pueue, config, record=False)
    explain.tick("shadow")
    first = next(task for task in explain.tasks if task.id == 1)
    failure, answer, notes = explain.outcome_hook.classify(first, profile_task(first, config, explain.settings))
    assert (failure.kind, answer) == ("quota", "")
    assert "retried as task 2 (quota) and task 3 (ok); superseded: task 3 made it good" in notes

    report = compose_report(config, read_decision_log(root / ".trefoil" / "governor.jsonl"), explain.tasks, clock(),
                            settings=explain.settings, report_settings=ReportSettings())
    data = report.to_dict()
    assert [(item["id"], item["superseded_by"]) for item in data["superseded"]] == [("1", "task 3 (ok)"),
                                                                                    ("2", "task 3 (ok)")]
    assert data["failed_by_class"] == {}  # no open failure: a later retry made them good
    assert data["retries"]["3"] == "retry of task 1 (quota) and task 2 (quota)"
    assert "## Superseded (2)" in report.markdown
    assert ("- 1 [codex] job: quota, superseded by task 3 (ok)\n  - retried as task 2 (quota) and task 3 (ok)\n"
            in report.markdown)
    assert not {call[0] for call in pueue.calls} & FORBIDDEN


def test_tasks_of_one_folder_with_other_labels_are_not_linked(root, clock):
    config = write_config(root, extra=FILES)
    task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    t0 = clock()
    review = run(1, t0, t0 + timedelta(hours=1), label="job-review", root=root)
    work = run(2, t0 + timedelta(hours=2), t0 + timedelta(hours=3), label="job", root=root)
    copy = run(3, t0 + timedelta(hours=4), t0 + timedelta(hours=5), label="job-rq", root=root)
    finished, settings = handler(config, [review, work, copy])
    notes = finished.classify(work, profile_task(work, config, settings))[2]
    assert notes == ["retried as task 3 (succeeded)"]  # the re-queue copy is a retry; the review is other work


# -- a wrapper's exit codes (issue 41, item 3) -------------------------------------------------------


def test_mapped_exit_codes_are_classified_as_mapped_and_unmapped_ones_stay_unknown(root, clock):
    config = write_config(root, extra=FILES + CODES)
    task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    t0 = clock()
    finished, settings = handler(config, [])
    assert dict(settings.reading.exit_codes) == {10: "blocked", 20: "quota"}
    found = {}
    for code in (10, 20, 1):
        task = run(code, t0, t0 + timedelta(hours=1), result="Failed", code=code, root=root)
        found[code] = finished.classify(task, profile_task(task, config, settings))[0]
    assert found[10].kind == "blocked" and "mapped to blocked by [governor] exit_codes" in found[10].evidence
    assert found[20].kind == "quota"
    assert found[1].kind == "unknown"
    assert failures.classify(20, "Error: usage limit, resets in 2h", exit_codes={20: "quota"}).reset_hint == "resets in 2h"
    assert failures.classify(130, exit_codes={130: "quota"}).kind == "quota"  # the wrapper's word wins over the default
    assert failures.classify(130).kind == "cancelled"


@pytest.mark.parametrize("table,problem", [
    ('exit_codes = { 10 = "needs-lead" }', "exit_codes: 10 = 'needs-lead' is not a failure kind"),
    ('exit_codes = { ten = "quota" }', "'ten' is not a whole-number exit code"),
    ('exit_codes = { 0 = "quota" }', "0 is a clean exit and cannot be mapped"),
    ('exit_codes = ["quota"]', "exit_codes must be a table"),
    ('partial_markers = "partial"', "partial_markers must be a list"),
    ("answer_grace_seconds = -1", "answer_grace_seconds must be a number"),
])
def test_bad_reading_settings_are_config_errors(root, table, problem):
    config = write_config(root, extra=f"[governor]\n{table}\n")
    with pytest.raises(ConfigError) as caught:
        load_governor_settings(config)
    assert any(problem in item for item in caught.value.problems), caught.value.problems


# -- done markers that say partial (issue 46, item 1) ------------------------------------------------


def test_a_partial_first_line_is_partial_and_a_normal_done_file_is_ok(root, clock, pueue):
    config = write_config(root, extra=FILES)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    for task_id, name in ((1, "half"), (2, "whole")):
        pueue.add(task_id, "Running", folder=task_folder(root, name, f"Fix the {name}.\n{TIME_BOX}\n", "low"),
                  started=clock(), root=root)
    pueue.add(3, folder=task_folder(root, "after", f"After the half.\n{TIME_BOX}\n", "low"), deps=[1], root=root)
    gov.tick("run")
    clock.advance(minutes=20)
    stamp(root / "work" / "half" / "DONE.txt", clock(), "\n\nPARTIAL: the parser is done, tests are not\n")
    stamp(root / "work" / "whole" / "DONE.txt", clock(), "Done: the parser is fixed and tested.\n")
    pueue.finish(1)
    pueue.finish(2)
    clock.advance(minutes=1)
    result = gov.tick("run")
    outcomes = {item.task_id: item for item in result.outcomes}
    assert (outcomes[1].decision, outcomes[1].failure_class, outcomes[1].handling) == ("failed", "partial",
                                                                                       "block_dependents")
    assert outcomes[1].evidence == "DONE.txt: PARTIAL: the parser is done, tests are not"
    assert (outcomes[2].decision, outcomes[2].failure_class) == ("finished", "ok")
    recorded = routing.load_history(root / ".trefoil").outcomes
    assert [(item.card, item.result) for item in recorded] == [("work/whole", "passed")]  # partial is never delivered
    assert result.decision(3).action == HOLD
    assert any("only partly done" in reason for reason in result.decision(3).reasons)

    report = compose_report(config, read_decision_log(root / ".trefoil" / "governor.jsonl"), gov.tasks, clock(),
                            settings=gov.settings, report_settings=ReportSettings()).to_dict()
    assert report["failed_by_class"] == {"partial": ["1"]}
    assert [item["id"] for item in report["finished"]] == ["2"]


@pytest.mark.parametrize("first_line,kind", [
    ("PARTIAL", "partial"), ("partial: tests left", "partial"), ("# Not done yet", "partial"), ("BLOCKED", "partial"),
    ("**Partial** - the docs are left", "partial"), ("Partially rewrote the parser; all tests pass.", "ok"),
    ("Done.", "ok"),
])
def test_the_partial_markers_read_the_first_non_empty_line_in_any_case(root, clock, first_line, kind):
    config = write_config(root, extra=FILES)
    folder = root / "work" / task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    task = run(1, clock(), clock() + timedelta(hours=1), root=root)
    stamp(folder / "REPORT.md", clock() + timedelta(minutes=30), f"\n  \n{first_line}\nmore\n")
    finished, settings = handler(config, [task])
    assert finished.classify(task, profile_task(task, config, settings))[0].kind == kind


def test_a_stated_blocker_keeps_its_meaning_and_the_markers_are_configurable(root, clock):
    config = write_config(root, extra=FILES + 'partial_markers = ["unfinished"]\n')
    folder = root / "work" / task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    task = run(1, clock(), clock() + timedelta(hours=1), root=root)
    report = stamp(folder / "REPORT.md", clock() + timedelta(minutes=30), "UNFINISHED - the tests are left\n")
    finished, settings = handler(config, [task])
    profile = profile_task(task, config, settings)
    assert finished.classify(task, profile)[0].kind == "partial"
    stamp(report, clock() + timedelta(minutes=30), "PARTIAL: tests left\n")  # not a marker in this config
    assert finished.classify(task, profile)[0].kind == "ok"
    stamp(folder / "NEEDS_LEAD.md", clock() + timedelta(minutes=31), "blocked: the input file is missing\n")
    stamp(report, clock() + timedelta(minutes=30), "UNFINISHED - waiting for the input\n")
    assert finished.classify(task, profile)[0].kind == "blocked"


# -- pauses (issue 46, item 2) ------------------------------------------------------------------------


def test_a_two_hour_pause_is_logged_once_with_its_duration(root, clock, pueue):
    config = write_config(root, extra=FILES)
    pueue.add(1, "Running", folder=task_folder(root, "long", f"Long.\n{TIME_BOX}\n", "low"), label="long",
              started=clock(), root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    clock.advance(minutes=10)
    pueue.set(1, status="Paused")  # the owner paused it; the governor never does
    paused_at = clock()
    for _ in range(4):
        gov.tick("run")
        clock.advance(minutes=20)
    gov = wired(root, clock, pueue, config)  # a restart in the middle of the pause says nothing again
    while clock() < paused_at + timedelta(hours=2):
        gov.tick("run")
        clock.advance(minutes=20)
    pueue.set(1, status="Running")
    gov.tick("run")
    clock.advance(minutes=5)
    gov.tick("run")
    rows = read_decision_log(root / ".trefoil" / "governor.jsonl")
    paused = [row for row in rows if row.get("event") == "paused"]
    resumed = [row for row in rows if row.get("event") == "resumed"]
    assert len(paused) == 1 and len(resumed) == 1
    assert (paused[0]["task"], paused[0]["lane"], paused[0]["paused_at"]) == (1, "codex", to_iso(paused_at))
    assert resumed[0]["paused_s"] == 7200 and resumed[0]["paused_for"] == "2h 0m"
    assert resumed[0]["notes"][0].startswith("paused 2h 0m")
    assert not {call[0] for call in pueue.calls} & FORBIDDEN


def test_a_pause_seen_by_both_modes_is_one_episode_and_a_finish_between_ticks_closes_it(clock):
    from trefoil.pausewatch import PauseWatch, episodes

    start = clock()
    watch = PauseWatch()
    task = ExternalTask(7, "agents", "Paused", label="job", start=start)
    clock.advance(minutes=10)
    [opened] = watch.observe([task], {"agents": "codex"}, clock(), "run")
    assert watch.observe([task], {"agents": "codex"}, clock() + timedelta(minutes=1), "run") == ()  # said once
    clock.advance(hours=1)
    done = ExternalTask(7, "agents", "Done", label="job", start=start, end=clock() - timedelta(minutes=20),
                        result="Success")
    clock.advance(minutes=1)
    [closed] = watch.observe([done], {"agents": "codex"}, clock(), "run")
    assert closed.resumed_at == done.end and closed.seconds() == 40 * 60
    assert closed.describe().endswith("Done (Success), resumed before that)")
    rows = [{"at": "x", "mode": mode, "event": item.event, **item.to_dict()}
            for mode in ("shadow", "run") for item in (opened, closed)]
    [episode] = episodes(rows)
    assert (episode.paused_at, episode.resumed_at) == (opened.paused_at, done.end)


def test_the_report_flags_an_answer_written_while_the_task_was_paused(root, clock, pueue):
    config = write_config(root, extra=FILES)
    for task_id, name in ((1, "stale"), (2, "fresh")):
        pueue.add(task_id, "Running", folder=task_folder(root, name, f"{name}.\n{TIME_BOX}\n", "low"), label=name,
                  started=clock(), root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    clock.advance(minutes=10)
    pueue.set(1, status="Paused")
    pueue.set(2, status="Paused")
    gov.tick("run")
    clock.advance(minutes=30)
    stamp(root / "work" / "stale" / "REPORT.md", clock(), "blocked by the engine lock; stopping here\n")
    clock.advance(minutes=90)
    pueue.set(1, status="Running")
    pueue.set(2, status="Running")
    gov.tick("run")
    clock.advance(minutes=10)
    stamp(root / "work" / "fresh" / "REPORT.md", clock(), "Done: the parser is fixed.\n")
    pueue.finish(1)
    pueue.finish(2)
    gov.tick("run")
    report = compose_report(config, read_decision_log(root / ".trefoil" / "governor.jsonl"), gov.tasks, clock(),
                            settings=gov.settings, report_settings=ReportSettings())
    paused = {item["task"]: item for item in report.to_dict()["paused"]}
    assert [item["file"] for item in paused[1]["stale"]] == ["REPORT.md"]
    assert paused[2]["stale"] == []  # written after it ran again
    assert paused[1]["paused_s"] == 7200
    assert "## Paused runs (2)" in report.markdown
    assert "REPORT.md written 2026-01-05 12:40 UTC while the task was paused, may be stale" in report.markdown


# -- gov explain -----------------------------------------------------------------------------------------


def test_gov_explain_shows_partial_the_retry_and_the_pause(root):
    from test_cli_gov import CONFIG, Cli

    (root / "trefoil.toml").write_text(CONFIG + "\n" + FILES, encoding="utf-8")
    cli = Cli(root)
    name = task_folder(root, "job", f"Fix the parser.\n{TIME_BOX}\n", "low")
    cli.pueue.add(1, "Running", folder=name, label="job", started=cli.clock(), root=root)
    cli("gov", "shadow", "--once")
    cli.pueue.set(1, status="Paused")
    cli("gov", "shadow", "--once")
    cli.clock.advance(hours=2)
    cli.pueue.set(1, status="Running")
    cli("gov", "shadow", "--once")
    stamp(root / "work" / "job" / "DONE.txt", cli.clock(), "PARTIAL: the tests are left\n")
    cli.pueue.finish(1)
    cli.clock.advance(minutes=5)
    cli.pueue.add(2, "Running", folder=name, label="job", started=cli.clock(), root=root)
    code, out, err = cli("gov", "explain", "1")
    assert code == 0, err
    assert "finished: partial (DONE.txt: PARTIAL: the tests are left); handling block_dependents" in out
    assert "note: retried as task 2 (running)" in out
    assert "pause: paused 2h 0m" in out
