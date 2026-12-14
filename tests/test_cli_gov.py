"""The governor-mode commands, called in-process against a fake pueue and fake hardware.
No test reaches a real queue: every pueue call goes to the fake, and an unexpected one fails."""

import json
from pathlib import Path

import pytest

from trefoil.cli import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE, Services, main
from trefoil.hardware import FakeBackend
from trefoil.hardware.fake import IDLE
from trefoil.power import CONFIRM_PHRASE

from conftest import Capture, ManualClock
from test_wiring import TIME_BOX, LoggingPueue, task_folder

CONFIG = """
[lanes.codex]
max_parallel = 2

[lanes.claude]
max_parallel = 1

[governor.groups]
agents = "codex"

[effort]
default = "medium"

[skills]
paths = ["skills"]

[quick.areas.docs]
allowed_writes = ["docs/**"]
rules = ["Keep pages short because they are read on small screens."]

[routing.categories]
docs = ["codex", "claude"]
"""


class Cli:
    def __init__(self, root: Path):
        self.root = root
        self.clock = ManualClock()
        self.pueue = LoggingPueue(self.clock)
        self.sleeps: list[float] = []

    def __call__(self, *argv):
        capture = Capture()
        services = Services(
            backend=lambda config: FakeBackend(IDLE),
            adapters=lambda config: {},
            clock=self.clock,
            out=capture.out,
            err=capture.err,
            pueue_run=self.pueue,
            sleep=self.sleep,
        )
        code = main(["--project", str(self.root), *argv], services)
        return code, capture.out.getvalue(), capture.err.getvalue()

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.clock.advance(seconds=seconds)


@pytest.fixture
def cli(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    return Cli(root)


def add(cli, task_id, name, brief, effort="low", **kwargs):
    return cli.pueue.add(task_id, folder=task_folder(cli.root, name, brief, effort), root=cli.root, **kwargs)


# -- gov ------------------------------------------------------------------------------------------


def test_gov_shadow_once_logs_decisions_and_releases_nothing(cli):
    add(cli, 1, "ok", f"Fix the parser.\n{TIME_BOX}\n")
    add(cli, 2, "unboxed", "Fix the parser and keep going.\n")
    code, out, err = cli("gov", "shadow", "--once")
    assert code == EXIT_OK, err
    assert "shadow: 1 would release, 1 skipped" in out
    assert "  release 1 (codex, Stashed) via enqueue" in out
    assert "  skip 2 (codex, Stashed): refused by a guard: time-box-missing" in out
    assert [call for call in cli.pueue.calls if call[0] != "status"] == []
    assert (cli.root / ".trefoil" / "governor.jsonl").is_file()


def test_gov_run_releases_and_loops_with_its_interval(cli):
    cli.pueue.groups["agents"]["parallel_tasks"] = 8  # a restarted daemon reset it
    add(cli, 1, "a", f"A.\n{TIME_BOX}\n")
    add(cli, 2, "b", f"B.\n{TIME_BOX}\n", effort="medium")
    code, out, _ = cli("gov", "run", "--ticks", "2", "--interval", "5")
    assert code == EXIT_OK
    assert cli.sleeps == [5.0]
    assert ["parallel", "--group", "agents", "2"] in cli.pueue.calls
    assert ["enqueue", "1"] in cli.pueue.calls and ["enqueue", "2"] in cli.pueue.calls
    assert not {call[0] for call in cli.pueue.calls} & {"kill", "pause", "restart", "remove", "reset"}


def test_gov_without_governed_groups_says_how_to_set_them(root):
    (root / "trefoil.toml").write_text("[lanes.codex]\nmax_parallel = 1\n", encoding="utf-8")
    code, _, err = Cli(root)("gov", "shadow", "--once")
    assert code == EXIT_USAGE and "[governor.groups]" in err


def test_gov_reports_a_queue_it_cannot_read(cli):
    def broken(argv, **kwargs):
        from types import SimpleNamespace

        return SimpleNamespace(returncode=1, stdout="", stderr="Error: Couldn't connect to daemon")

    cli.pueue = broken
    code, out, _ = cli("gov", "shadow", "--once")
    assert code == EXIT_PROBLEMS
    assert "error: cannot read the queue" in out


def test_gov_status_and_explain(cli):
    add(cli, 1, "ok", f"Fix the parser.\n{TIME_BOX}\n")
    add(cli, 2, "fix_r3", f"Polish the door.\n{TIME_BOX}\n")
    code, out, _ = cli("gov", "status")
    assert code == EXIT_OK and "No governor decisions yet" in out
    cli("gov", "shadow", "--once")

    code, out, _ = cli("gov", "status")
    assert code == EXIT_OK and "full power is off" in out
    lines = {line.split()[0]: line for line in out.splitlines() if line[:1].isdigit()}
    assert "release (shadow)" in lines["1"]
    assert "hold" in lines["2"] and "ROUND_OK.txt" in lines["2"]
    code, out, _ = cli("gov", "status", "--json")
    assert {str(row["task"]) for row in json.loads(out)["tasks"]} == {"1", "2"}

    log = cli.root / ".trefoil" / "governor.jsonl"
    before = log.read_text(encoding="utf-8")
    code, out, _ = cli("gov", "explain", "2")
    assert code == EXIT_OK
    assert "lane codex" in out and "effort low (file): EFFORT.txt in the task folder" in out
    assert "decision now: hold" in out
    assert "rework-round-budget: " not in out and "rework-round-budget [needs ROUND_OK.txt" in out
    assert "last logged: hold" in out
    assert log.read_text(encoding="utf-8") == before  # explain writes nothing
    code, _, err = cli("gov", "explain", "99")
    assert code == EXIT_USAGE and "task 99 is not in the queue" in err


def test_gov_explain_classifies_a_finished_task(cli):
    add(cli, 1, "done", f"Done.\n{TIME_BOX}\n", status="Running", started=cli.clock())
    cli.pueue.logs[1] = "STOP: timed out waiting for the engine lock after 4 min"
    cli.pueue.finish(1, {"Failed": 128})
    code, out, _ = cli("gov", "explain", "1")
    assert code == EXIT_OK
    assert "finished: lock-timeout" in out and "handling requeue_later" in out


# -- quick, guards, lint ------------------------------------------------------------------------------


def test_quick_writes_a_task_folder_with_the_planner_tier(cli):
    code, out, _ = cli("quick", "Tidy the install page.", "--area", "docs", "--lane", "codex", "--dir", "work/tidy", "--dry-run")
    assert code == EXIT_OK and "===== TASK.md" in out and "(dry run: nothing written" in out
    assert not (cli.root / "work" / "tidy").exists()
    code, out, _ = cli("quick", "Tidy the install page.", "--area", "docs", "--lane", "codex", "--dir", "work/tidy")
    assert code == EXIT_OK and "effort medium: default tier medium" in out
    assert (cli.root / "work" / "tidy" / "EFFORT.txt").read_text(encoding="utf-8") == "medium\n"
    code, _, err = cli("quick", "Again.", "--area", "nope", "--lane", "codex", "--dir", "work/x")
    assert code == EXIT_USAGE and "unknown area 'nope'" in err


def test_guards_list_test_proposals_and_accept(cli):
    code, out, _ = cli("guards", "list")
    assert code == EXIT_OK and "time-box-missing  [refuse]  (built-in)" in out
    code, out, _ = cli("guards", "test")
    assert code == EXIT_OK and "examples behaved as stated" in out
    code, out, _ = cli("guards", "proposals")
    assert code == EXIT_OK and out.strip() == "No guard proposals."

    folder = cli.root / ".trefoil" / "proposals"
    folder.mkdir(parents=True)
    (folder / "flaky-widget.toml").write_text(
        '[[guards.rules]]\nname = "flaky-widget"\nincident = "the widget step failed twice"\naction = "warn"\n'
        'reason = "check the widget first"\nwhen.brief_regex = "(?i)widget"\n'
        'examples.pass = [{ brief = "Other work." }]\nexamples.fail = [{ brief = "Fix the widget." }]\n',
        encoding="utf-8")
    code, out, _ = cli("guards", "proposals")
    assert "flaky-widget" in out
    code, out, _ = cli("guards", "accept", "flaky-widget")
    assert code == EXIT_OK and "accepted flaky-widget" in out
    code, out, _ = cli("guards", "list")
    assert "flaky-widget  [warn]  (trefoil.toml)" in out
    code, _, err = cli("guards", "accept", "missing")
    assert code == EXIT_PROBLEMS and "no proposal named 'missing'" in err


def test_lint_reports_issues_and_fails_on_errors(cli):
    brief = cli.root / "brief.md"
    brief.write_text("Do the thing.\n", encoding="utf-8")
    code, out, _ = cli("lint", str(brief))
    assert code == EXIT_PROBLEMS and out.startswith("brief lint: ")
    code, out, _ = cli("lint", str(brief), "--json")
    assert all({"id", "severity", "message"} <= set(item) for item in json.loads(out))
    code, _, err = cli("lint", str(cli.root / "missing.md"))
    assert code == EXIT_USAGE and "cannot read" in err


# -- report, power, route, method, skills ----------------------------------------------------------


def test_report_prints_writes_and_remembers_when(cli):
    add(cli, 1, "a", f"A.\n{TIME_BOX}\n", status="Running", started=cli.clock())
    cli("gov", "run", "--once")
    cli.pueue.logs[1] = "Error: rate limit exceeded (429 Too Many Requests)"
    cli.pueue.finish(1, {"Failed": 1})
    cli.clock.advance(minutes=1)
    cli("gov", "run", "--once")
    code, out, err = cli("report", "--no-deliver")
    assert code == EXIT_OK and "# Trefoil report" in out and "## Modes" in out and "quota" in out
    assert not (cli.root / ".trefoil" / "reports").exists()
    code, out, err = cli("report", "--json")
    assert code == EXIT_OK and json.loads(out)["failed_by_class"] == {"quota": ["1"]}
    assert "report written to" in err
    assert len(list((cli.root / ".trefoil" / "reports").glob("report-*.md"))) == 1
    assert (cli.root / ".trefoil" / "report_state.json").is_file()


def test_power_needs_the_typed_phrase_and_ends(cli):
    code, _, err = cli("power", "full", "--until", "2h", "--confirm", "yes")
    assert code == EXIT_USAGE and CONFIRM_PHRASE in err
    code, out, _ = cli("power", "full", "--until", "2h", "--confirm", CONFIRM_PHRASE)
    assert code == EXIT_OK and out.startswith("full power until")
    code, out, _ = cli("power", "status", "--json")
    assert json.loads(out)["on"] is True
    code, out, _ = cli("power", "off")
    assert out.strip() == "full power is now off"
    code, out, _ = cli("power", "status")
    assert out.strip() == "full power is off"
    log = (cli.root / ".trefoil" / "power.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["event"] for line in log] == ["refused", "start", "stop"]


def test_route_explain_scores_the_candidates(cli):
    code, out, _ = cli("route", "explain", "docs")
    assert code == EXIT_OK and "candidates codex, claude" in out and "next lane: codex" in out
    (cli.root / "trefoil.toml").write_text(CONFIG + '\n[policy]\nhard_limits = [{ name = "no-secrets", text = '
                                           '"never share credentials", patterns = ["(?i)password dump"] }]\n',
                                           encoding="utf-8")
    code, out, _ = cli("route", "explain", "docs", "--text", "Prepare a password dump.")
    assert code == EXIT_PROBLEMS and "refused: hard limit 'no-secrets'" in out


def test_method_suggest_scores_with_reasons(cli):
    code, out, _ = cli("method", "suggest", "3d", "--need", "role=hero", "--need", "count=2")
    assert code == EXIT_OK and out.startswith("hardware: VRAM") and "1. " in out
    code, out, _ = cli("method", "suggest", "video", "--json")
    assert all("reasons" in item for item in json.loads(out))
    code, _, err = cli("method", "suggest", "3d", "--need", "colour=blue")
    assert code == EXIT_USAGE and "unknown key 'colour'" in err
    code, _, err = cli("method", "suggest", "3d", "--need", "novalue")
    assert code == EXIT_USAGE and "KEY=VALUE" in err


def test_skills_suggest_ranks_local_skills(cli):
    skill = cli.root / "skills" / "release-notes"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: release-notes\ndescription: Write release notes from a changelog.\n---\n"
                                    "Body text that is never read.\n", encoding="utf-8")
    code, out, _ = cli("skills", "suggest", "Draft the release notes for the next version")
    assert code == EXIT_OK and out.startswith("release-notes")
    code, out, _ = cli("skills", "suggest", "Paint the fence")
    assert out.strip() == "No skill matches this brief."


def test_the_offline_guard_refuses_a_real_queue(tmp_path):
    import subprocess

    from trefoil.executors import PueueClient, PueueError

    with pytest.raises((AssertionError, PueueError)):
        PueueClient(exe=str(tmp_path / "pueue.exe")).status()
    with pytest.raises(AssertionError, match="real queue"):
        subprocess.run(["pueue", "status"], capture_output=True)
