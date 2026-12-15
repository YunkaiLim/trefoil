"""Acceptance debt: finished tasks nobody reviewed. A manual clock, the fake queue, a stub hook
and a stub `gh`; nothing here reaches a real queue or the network."""

import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from trefoil import debt, report
from trefoil.cli import EXIT_OK
from trefoil.report import ReportError, ReportSettings
from trefoil.wiring import read_decision_log

from test_cli_gov import CONFIG, Cli
from test_wiring import TIME_BOX, LoggingPueue, task_folder, wired, write_config

DEBT = "[report]\ndebt_minutes = 30\n"


def rows(path):
    return [row for row in read_decision_log(path) if row.get("event") == "debt"]


def finished(queue, clock, root, task_id, name, result="Success"):
    queue.add(task_id, "Running", folder=task_folder(root, name, f"Do it.\n{TIME_BOX}\n", "low"), root=root,
              started=clock(), label=name)
    queue.finish(task_id, result)


def mark(root, clock, name, file="REVIEWED.md", at=None):
    path = root / "work" / name / file
    path.write_text("ok\n", encoding="utf-8")
    stamp = (at or clock()).timestamp()
    os.utime(path, (stamp, stamp))  # the test clock, not the machine's
    return path


def test_settings_defaults_and_every_problem_is_listed():
    assert ReportSettings().debt == debt.DebtSettings() and not ReportSettings().debt.enabled
    settings = ReportSettings.from_table({"debt_minutes": 45, "debt_markers": ["REVIEWED*.md", "review\\ok.txt"],
                                          "debt_repos": ["example-org/widgets", "example-org/widgets"]})
    assert settings.debt == debt.DebtSettings(45.0, ("REVIEWED*.md", "review/ok.txt"), ("example-org/widgets",))
    with pytest.raises(ReportError) as caught:
        ReportSettings.from_table({"debt_minutes": -1, "debt_markers": ["../REVIEWED.md"], "debt_repos": ["--flag/x", "plain"]})
    text = "\n".join(caught.value.problems)
    assert "debt_minutes must be a number of 0 or more" in text and "debt_markers must be" in text and "debt_repos must be" in text


@pytest.mark.parametrize("mode", ["run", "shadow"])
def test_one_debt_row_per_task_per_episode(root, clock, mode):
    config = write_config(root, extra=DEBT)
    queue = LoggingPueue(clock)
    finished(queue, clock, root, 1, "first")
    gov = wired(root, clock, queue, config)
    assert not gov.tick(mode).owed
    clock.advance(minutes=30)
    assert not gov.tick(mode).owed  # exactly at the line: not yet
    finished(queue, clock, root, 2, "second")
    clock.advance(seconds=1)
    [item] = gov.tick(mode).owed
    assert (item.task, item.lane, item.folder, item.label) == (1, "codex", "work/first", "first")
    assert item.describe().startswith("task 1 (first) on lane codex finished ")
    assert "(Done (Success)), unreviewed for 30 min: no review marker in work/first" in item.describe()
    clock.advance(minutes=20)
    assert not gov.tick(mode).owed  # the episode of task 1 goes on; task 2 is not old enough
    clock.advance(minutes=11)
    assert [item.task for item in gov.tick(mode).owed] == [2]
    assert [(row["task"], row["mode"]) for row in rows(gov.log_path)] == [(1, mode), (2, mode)]
    assert not {call[0] for call in queue.calls} & {"kill", "pause", "remove", "clean", "restart", "reset", "send"}


def test_a_marker_or_an_accepting_outcome_row_ends_the_debt(root, clock):
    config = write_config(root, extra=DEBT + 'debt_markers = ["REVIEWED*.md", "ACCEPTED.txt"]\n')
    queue = LoggingPueue(clock)
    for task_id, name in ((1, "marker"), (2, "row"), (3, "open"), (4, "other-marker")):
        finished(queue, clock, root, task_id, name)
    stale = clock() - timedelta(hours=2)
    mark(root, clock, "open", "REVIEWED_round1.md", at=stale)  # from an earlier round in the same folder
    clock.advance(minutes=31)
    mark(root, clock, "marker", "REVIEWED_by_lead.md")
    mark(root, clock, "other-marker", "ACCEPTED.txt")
    gov = wired(root, clock, queue, config)
    gov.log_path.parent.mkdir(parents=True, exist_ok=True)
    with gov.log_path.open("a", encoding="utf-8") as log:
        log.write(json.dumps({"at": clock().isoformat(), "event": "outcome", "task": 2, "accepted": True}) + "\n")
        log.write(json.dumps({"at": stale.isoformat(), "event": "outcome", "task": 3, "accepted": True}) + "\n")  # an older run
    assert [item.task for item in gov.tick("run").owed] == [3]
    # accepted later: the episode ends, and a marker that goes away starts a new one
    marker = mark(root, clock, "open")
    clock.advance(minutes=1)
    assert not gov.tick("run").owed and gov.debt_items(gov.tasks, clock()) == []
    marker.unlink()
    clock.advance(minutes=1)
    assert [item.task for item in gov.tick("run").owed] == [3]
    assert [row["task"] for row in rows(gov.log_path)] == [3, 3]


def test_a_restart_does_not_repeat_a_reported_task_and_other_groups_are_ignored(root, clock):
    config = write_config(root, extra=DEBT)
    queue = LoggingPueue(clock, {"agents": 2, "tools": 2})
    finished(queue, clock, root, 1, "mine")
    queue.add(2, "Running", group="tools", started=clock())
    queue.finish(2)
    queue.add(3, "Running", started=clock())  # no task folder
    queue.finish(3, "Failed")
    clock.advance(minutes=45)
    first = wired(root, clock, queue, config).tick("run")
    assert [(item.task, item.folder) for item in first.owed] == [(1, "work/mine"), (3, "")]
    assert "it has no task folder for a review marker" in first.owed[1].describe()
    clock.advance(minutes=5)
    again = wired(root, clock, queue, config)  # a new process
    assert not again.tick("run").owed
    assert len(again.debt_items(again.tasks, clock())) == 2  # still owed, and still in the owner report
    assert [item.task for item in wired(root, clock, queue, config).tick("shadow").owed] == [1, 3]  # shadow keeps its own


def test_the_debt_list_is_off_by_default(root, clock):
    config = write_config(root)
    queue = LoggingPueue(clock)
    finished(queue, clock, root, 1, "old")
    clock.advance(hours=5)
    gov = wired(root, clock, queue, config)
    assert not gov.tick("run").owed and not rows(gov.log_path)


def test_the_loop_sends_one_short_report_and_the_owner_report_lists_what_is_still_open(root, monkeypatch):
    (root / "trefoil.toml").write_text(
        CONFIG + '\n[report]\ndebt_minutes = 30\nhook = ["stub", "{path}"]\ndebt_repos = ["example-org/widgets"]\n', encoding="utf-8")
    cli = Cli(root)
    finished(cli.pueue, cli.clock, root, 1, "alpha")
    finished(cli.pueue, cli.clock, root, 2, "beta")
    cli.clock.advance(minutes=40)
    calls = []

    def stub(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    deliver = report.deliver
    monkeypatch.setattr(report, "deliver", lambda *args, **kw: deliver(*args, run=stub, **kw))
    code, out, err = cli("gov", "shadow", "--ticks", "2", "--interval", "30")
    assert code == EXIT_OK and out.count("unreviewed: task") == 2 and not calls  # shadow logs, and calls no hook
    code, out, err = cli("gov", "run", "--ticks", "3", "--interval", "30")
    assert code == EXIT_OK, err
    assert out.count("unreviewed: task") == 2
    [argv] = calls
    path = Path(argv[-1])
    text = path.read_text(encoding="utf-8")
    assert path.name.startswith("debt-report-") and text.startswith("# Finished work waiting for review")
    assert "task 1 (alpha)" in text and "task 2 (beta)" in text and "REVIEWED*.md" in text
    assert [entry["task"] for entry in json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))["debt"]] == [1, 2]
    assert not (root / ".trefoil/report_state.json").exists()  # the periodic cursor is left alone

    created = (cli.clock() - timedelta(hours=14)).isoformat()
    fresh = (cli.clock() - timedelta(minutes=5)).isoformat()
    asked = []

    def gh(argv, **kwargs):
        asked.append(argv)
        pulls = [{"number": 7, "title": "Add the retry\nloop", "createdAt": created, "url": "https://example.com/pr/7", "isDraft": False},
                 {"number": 8, "title": "Fresh", "createdAt": fresh, "url": "https://example.com/pr/8", "isDraft": True}, "junk"]
        return SimpleNamespace(returncode=0, stdout=json.dumps(pulls), stderr="")

    cli.gh = gh
    mark(root, cli.clock, "alpha")
    code, out, err = cli("report", "--no-deliver")
    assert code == EXIT_OK, err
    assert asked == [["gh", "pr", "list", "--repo", "example-org/widgets", "--state", "open", "--limit", "100",
                      "--json", "number,title,createdAt,url,isDraft"]]
    assert "## Unreviewed (2)" in out and "task 2 (beta)" in out and "task 1 (alpha)" not in out
    assert "- example-org/widgets#7 open for 14 h: Add the retry loop" in out and "#8" not in out


@pytest.mark.parametrize("failure,expected", [
    (FileNotFoundError("gh"), "the gh command was not found"),
    (subprocess.TimeoutExpired("gh", 10), "gh did not answer in 10 s"),
    (SimpleNamespace(returncode=1, stdout="", stderr="error connecting to the server\nmore"), "gh exited 1 (error connecting to the server)"),
    (SimpleNamespace(returncode=0, stdout="not json", stderr=""), "gh did not answer with a JSON list"),
])
def test_pull_requests_that_cannot_be_read_become_one_note(root, failure, expected):
    (root / "trefoil.toml").write_text(CONFIG + '\n[report]\ndebt_minutes = 30\ndebt_repos = ["example-org/widgets"]\n',
                                       encoding="utf-8")
    cli = Cli(root)

    def gh(argv, **kwargs):
        if isinstance(failure, BaseException):
            raise failure
        return failure

    cli.gh = gh
    code, out, err = cli("report", "--no-deliver")
    assert code == EXIT_OK, err
    assert "## Unreviewed (0)\n- none\n- open pull requests of example-org/widgets were not read: " + expected in out
    code, out, _ = cli("report", "--no-deliver", "--json")
    assert json.loads(out)["unreviewed"]["notes"] and json.loads(out)["unreviewed"]["tasks"] == []


def test_without_debt_minutes_the_owner_report_has_no_section_and_asks_nobody(root):
    (root / "trefoil.toml").write_text(CONFIG + '\n[report]\ndebt_repos = ["example-org/widgets"]\n', encoding="utf-8")
    cli = Cli(root)
    cli.gh = lambda argv, **kwargs: pytest.fail("gh must not be called while the debt list is off")
    code, out, err = cli("report", "--no-deliver")
    assert code == EXIT_OK and "Unreviewed" not in out, err
