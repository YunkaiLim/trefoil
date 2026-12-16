"""The governor-mode commands, called in-process against a fake pueue and fake hardware.
No test reaches a real queue: every pueue call goes to the fake, and an unexpected one fails."""

import json
from datetime import timedelta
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
        self.terminal = False  # whether a person is at the terminal
        self.typing = None  # (prompt) -> the line typed in answer
        self.prompts: list[str] = []
        self.processes: list = []  # the fake process table (danger.ProcessInfo)
        self.commit = None  # the fake commit charge in percent
        self.gh = None  # stands in for `gh pr list` ([report] debt_repos); None: the real subprocess.run
        self.reading = IDLE  # what the fake machine reads

    def ask(self, prompt):
        self.prompts.append(prompt)
        return self.typing(prompt) if self.typing else ""

    def __call__(self, *argv):
        capture = Capture()
        services = Services(
            backend=lambda config: FakeBackend(self.reading),
            adapters=lambda config: {},
            clock=self.clock,
            out=capture.out,
            err=capture.err,
            pueue_run=self.pueue,
            sleep=self.sleep,
            ask=self.ask,
            interactive=lambda: self.terminal,
            processes=lambda: list(self.processes),
            commit_percent=lambda: self.commit,
            gh_run=self.gh,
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


def test_gov_explain_a_paused_task_runs_no_guards(cli):
    (cli.root / "trefoil.toml").write_text(CONFIG + "\n[governor]\npaused_by_governor = [1]\n", encoding="utf-8")
    add(cli, 1, "resume", "No time box in this brief.\n", status="Paused", started=cli.clock())
    add(cli, 2, "owners", "No time box in this brief.\n", status="Paused", started=cli.clock())
    code, out, _ = cli("gov", "explain", "1")
    assert code == EXIT_OK and "decision now: release via start" in out
    assert "guards: not run for a paused task" in out and "time-box-missing" not in out
    code, out, _ = cli("gov", "explain", "2")
    assert code == EXIT_OK and "not a candidate: paused outside the governor" in out
    assert "guards: not run for a paused task" in out


def test_gov_explain_classifies_a_finished_task(cli):
    add(cli, 1, "done", f"Done.\n{TIME_BOX}\n", status="Running", started=cli.clock())
    cli.pueue.logs[1] = "STOP: timed out waiting for the engine lock after 4 min"
    cli.pueue.finish(1, {"Failed": 128})
    code, out, _ = cli("gov", "explain", "1")
    assert code == EXIT_OK
    assert "finished: lock-timeout" in out and "handling requeue_later" in out


def test_gov_explain_shows_after_waits_and_the_order_position(cli):
    toml = cli.root / "trefoil.toml"
    toml.write_text(toml.read_text(encoding="utf-8").replace(
        "[governor.groups]", '[governor]\norder_file = "release-order.toml"\n\n[governor.groups]'), encoding="utf-8")
    (cli.root / "release-order.toml").write_text("order = [3, 2]\n", encoding="utf-8")
    add(cli, 1, "first", f"Build it.\n{TIME_BOX}\n", status="Running", started=cli.clock())
    add(cli, 2, "second", f"Use the build.\n{TIME_BOX}\n")
    (cli.root / "work" / "second" / "AFTER.txt").write_text("1\n", encoding="utf-8")
    add(cli, 3, "third", f"Something else.\n{TIME_BOX}\n")
    code, out, _ = cli("gov", "explain", "2")
    assert code == EXIT_OK and "after: 1 (released only once each of these succeeded)" in out
    assert "decision now: hold" in out and "  - waiting for #1 (Running)" in out
    code, out, _ = cli("gov", "explain", "3")
    assert code == EXIT_OK and "  note: order position 1 of 2 (release-order.toml)" in out


@pytest.mark.parametrize("argv", [
    ("gov", "shadow", "--once", "--interval", "nan"),
    ("gov", "shadow", "--ticks", "2", "--interval", "inf"),
    ("gov", "run", "--once", "--interval", "-5"),
    ("gov", "agreement", "--window-min", "nan"),
    ("gov", "agreement", "--window-min", "1e12"),
    ("gov", "agreement", "--tick-s", "inf"),
    ("gov", "agreement", "--tick-s", "nan"),
    ("gov", "agreement", "--since", "999999999d"),
])
def test_gov_refuses_numbers_that_are_not_finite_or_too_large(cli, argv):
    """Audit 2, medium: NaN, infinity and an overflowing span crashed with a traceback."""
    code, _, err = cli(*argv)
    assert code == EXIT_USAGE and "trefoil: " in err and "Traceback" not in err
    assert [call for call in cli.pueue.calls if call[0] != "status"] == []


def _log_rows(cli, *rows):
    state = cli.root / ".trefoil"
    state.mkdir(exist_ok=True)
    with (state / "governor.jsonl").open("a", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


def test_gov_explain_names_an_event_row_and_the_groups_config_note(cli):
    """Audit 2, medium: `last logged: None` for an event row, and no group-level config note."""
    from trefoil.timeutil import to_iso

    add(cli, 1, "seen", f"Ran by itself.\n{TIME_BOX}\n", status="Running", started=cli.clock())
    cli.pueue.groups["agents"]["parallel_tasks"] = 5
    _log_rows(cli, {"at": to_iso(cli.clock()), "mode": "run", "event": "unreleased", "task": 1, "group": "agents"})
    code, out, _ = cli("gov", "explain", "1")
    assert code == EXIT_OK
    assert "last logged: unreleased at " in out and "last logged: None" not in out
    assert "config note: group agents parallel is 5, lane codex cap is 2" in out


SCALED = """
[lanes.codex]
max_parallel = 2
scale = [{ ram_free_mb_below = 12288, cap = 1 }, { ram_free_mb_at_least = 16384, cap = 2 }]

[governor.groups]
agents = "codex"
"""


def test_gov_explain_decides_with_run_modes_scaled_caps(cli):
    """Audit 2, medium: explain read shadow's scaled caps also where gov run is the one deciding."""
    from trefoil.timeutil import to_iso

    (cli.root / "trefoil.toml").write_text(SCALED, encoding="utf-8")
    add(cli, 1, "running", f"A.\n{TIME_BOX}\n", status="Running", started=cli.clock())
    add(cli, 2, "waiting", f"B.\n{TIME_BOX}\n")
    state = cli.root / ".trefoil"
    state.mkdir(exist_ok=True)
    scale_file = state / "governor_scale.json"
    scale_file.write_text(json.dumps({"run": {"codex": 1}, "shadow": {"codex": 2}}), encoding="utf-8")
    _log_rows(cli, {"at": to_iso(cli.clock()), "mode": "run", "event": "tick", "candidates": 1})
    before = scale_file.read_text(encoding="utf-8")
    code, out, _ = cli("gov", "explain", "2")  # the newest log line is run mode's
    assert code == EXIT_OK and "decided as shadow would, with the scaled lane caps of run mode" in out
    assert "decision now: hold" in out and "lane codex scaled cap 1 reached" in out
    code, out, _ = cli("gov", "explain", "2", "--mode", "shadow")
    assert "decision now: release" in out and "scaled cap 1" not in out
    assert scale_file.read_text(encoding="utf-8") == before  # explain writes nothing
    assert [call for call in cli.pueue.calls if call[0] != "status"] == []


def test_gov_explain_names_the_disk_growers_and_the_counted_estimate(cli):
    """Audit 2, medium: a disk hold in explain lost its growers, and a GPU task's estimate was not shown."""
    from dataclasses import replace

    from trefoil.timeutil import to_iso

    (cli.root / "trefoil.toml").write_text(CONFIG + """
[hardware.thresholds]
disk_free_mb_min = 25600

[hardware.estimates.gpu-heavy]
gpu_vram_mb = 6000
ram_mb = 6000

[governor]
disk_sample_minutes = 5
""", encoding="utf-8")
    cli.reading = replace(IDLE, disk_free_mb=10000.0)
    started = cli.clock() - timedelta(minutes=20)
    add(cli, 1, "grower", f"Bake.\n{TIME_BOX}\n", status="Running", started=started)
    folder = cli.root / "work" / "gpu"
    task_folder(cli.root, "gpu", f"Render it.\n{TIME_BOX}\n")
    (folder / "RESOURCES.txt").write_text("slot:gpu-heavy\n", encoding="utf-8")
    cli.pueue.add(2, folder="gpu", root=cli.root)
    sample = {"task": 1, "start": to_iso(started), "folder": "work/grower"}
    _log_rows(cli, {"at": to_iso(cli.clock() - timedelta(minutes=10)), "mode": "shadow", "event": "disk",
                    "tasks": [{**sample, "mb": 100.0}]},
              {"at": to_iso(cli.clock() - timedelta(minutes=2)), "mode": "shadow", "event": "disk",
               "tasks": [{**sample, "mb": 3200.0}]})
    code, out, _ = cli("gov", "explain", "2")
    assert code == EXIT_OK
    assert "free disk 10000 MB is below the 25600 MB minimum (largest disk growth among running tasks: task 1" in out
    assert "counted at admission with ram_mb:6000 from [hardware.estimates.gpu-heavy] ram_mb; vram_mb:6000 from " in out


def test_gov_prints_an_unchanged_hold_once_although_a_live_number_moves(cli):
    """Issue 49: stdout keys a decision by its reasons' templates, notes included."""
    from dataclasses import replace
    from itertools import cycle

    (cli.root / "trefoil.toml").write_text(CONFIG + "\n[hardware.thresholds]\nram_free_mb_min = 30000\n", encoding="utf-8")
    add(cli, 1, "short", f"Fix the parser.\n{TIME_BOX}\n")
    used = cycle([4000.0, 4010.0, 4025.0, 4005.0])
    cli.reading = lambda: replace(IDLE, ram_used_mb=next(used))
    code, out, _ = cli("gov", "shadow", "--ticks", "4", "--interval", "30")
    assert code == EXIT_OK
    assert out.count("  hold 1 (codex, Stashed): ") == 1 and "free RAM 28000 MB is below the 30000 MB minimum" in out
    lines = out.splitlines()
    first = next(index for index, line in enumerate(lines) if line.startswith("  hold 1 "))
    notes = [line for line in lines[first + 1:] if line.startswith("      note: ")]
    assert notes and all(out.count(note) == 1 for note in notes)  # its notes once too
    rows = [json.loads(line) for line in (cli.root / ".trefoil" / "governor.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len([row for row in rows if row.get("task") == 1]) == 1


def test_the_report_counts_a_delayed_copy_as_scheduled_not_held(cli):
    """Issue 49: a copy the queue enqueues by itself later is not held, and an idle lane whose only
    waiting task is such a copy is not told to check why its tasks are held."""
    later = cli.clock() + timedelta(days=2)
    add(cli, 1, "copy", f"Do it again.\n{TIME_BOX}\n", enqueue_at=later)
    code, out, _ = cli("gov", "shadow", "--once")
    assert "skip 1 (codex, Stashed): the queue enqueues it by itself at " in out
    code, out, _ = cli("report", "--json", "--no-deliver")
    data = json.loads(out)
    assert data["held"] == [] and [item["id"] for item in data["scheduled"]] == ["1"]
    assert data["lanes"]["codex"]["scheduled"] == 1 and data["lanes"]["codex"]["held"] == 0
    assert data["lanes"]["codex"]["stashed"] == 0
    (idle,) = [line for line in data["suggestions"] if line.startswith("lane codex has been idle")]
    assert "check why they are held" not in idle
    assert "with nothing ready to run: 1 scheduled (next at " in idle and "enqueued by the queue itself" in idle
    assert data["idle"][0]["backlog"] == 0 and data["idle"][0]["scheduled"] == 1
    code, out, _ = cli("report", "--no-deliver")
    assert "| lane | running | paused | held | stashed | queued | scheduled |" in out and "| codex | 0 | 0 | 0 | 0 | 0 | 1 |" in out
    assert "- scheduled: 1 [codex], enqueued by the queue at " in out


def test_gov_status_shows_a_scaled_lane_cap(cli):
    toml = cli.root / "trefoil.toml"
    toml.write_text(toml.read_text(encoding="utf-8").replace(
        "[lanes.codex]\nmax_parallel = 2\n",
        "[lanes.codex]\nmax_parallel = 2\nscale = [{ ram_free_mb_below = 12288, cap = 1 }, "
        "{ ram_free_mb_at_least = 16384, cap = 2 }]\n"), encoding="utf-8")
    cli("gov", "shadow", "--once")  # the fake machine has 28000 MB free
    code, out, _ = cli("gov", "status")
    assert code == EXIT_OK
    assert "lane codex cap 2 of max_parallel 2 since" in out and "averaged free RAM 28000 MB is at least 16384 MB" in out
    code, out, _ = cli("gov", "status", "--json")
    assert json.loads(out)["lane_caps"]["codex"]["cap"] == 2


def _memory_alert_setup(cli, hook):
    from trefoil.danger import ProcessInfo

    toml = cli.root / "trefoil.toml"
    toml.write_text(toml.read_text(encoding="utf-8") + f"\n[report]\ndanger_ram_free_mb = 30000\nhook = {json.dumps(hook)}\n",
                    encoding="utf-8")  # the fake machine has 28000 MB free
    add(cli, 1, "heavy", f"Bake the lights.\n{TIME_BOX}\n", status="Running", started=cli.clock())
    command = cli.pueue.tasks[1]["command"]
    cli.processes = [ProcessInfo(50, 1, "sh", 2, ("sh", "-c", command)),
                     ProcessInfo(51, 50, "engine", 36000, ("engine", "-headless")),
                     ProcessInfo(60, 1, "browser", 3000, ("browser",))]


def test_gov_writes_one_memory_alert_naming_the_owning_task(cli):
    import sys

    hook = [sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1] + '.hooked').write_text('x')", "{path}"]
    _memory_alert_setup(cli, hook)
    code, out, err = cli("gov", "shadow", "--ticks", "3", "--interval", "30")
    assert code == EXIT_OK
    reports = cli.root / ".trefoil" / "reports"
    alerts = sorted(reports.glob("alert-*.md"))
    assert len(alerts) == 1
    assert list(reports.glob("*.hooked")) == []  # shadow never runs a delivery hook, the memory alert's neither
    text = alerts[0].read_text(encoding="utf-8")
    assert "free RAM 28000 MB is below the danger line of 30000 MB" in text
    assert "| 51 | engine | 36,000 MB | task #1 |" in text and "| 60 | browser | 3,000 MB | unknown |" in text
    assert "memory alert written to" in out + err
    assert not any(call[0] in ("kill", "pause", "remove") for call in cli.pueue.calls)


def test_gov_run_hands_the_memory_alert_to_the_report_hook_once(cli):
    import sys

    hook = [sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1] + '.hooked').write_text('x')", "{path}"]
    _memory_alert_setup(cli, hook)
    code, _, err = cli("gov", "run", "--ticks", "3", "--interval", "30")
    assert code == EXIT_OK, err
    reports = cli.root / ".trefoil" / "reports"
    assert len(sorted(reports.glob("alert-*.md"))) == 1 and len(list(reports.glob("alert-*.hooked"))) == 1


def test_gov_shadow_memory_alert_runs_no_hook_even_a_failing_one(cli):
    """Audit 2 (a): a hook that would fail (or write anything) is never started by shadow."""
    import sys

    marker = cli.root / "hook_fired.txt"
    hook = [sys.executable, "-c", f"import pathlib; pathlib.Path({str(marker)!r}).write_text('x'); raise SystemExit(3)"]
    _memory_alert_setup(cli, hook)
    code, out, _ = cli("gov", "shadow", "--once")
    assert code == EXIT_OK and not marker.exists()
    assert "memory alert written to" in out
    code, out, _ = cli("gov", "run", "--once")  # run mode: the same alert is due only after the cool-down
    assert not marker.exists()
    cli.clock.advance(minutes=31)
    code, out, _ = cli("gov", "run", "--once")
    assert marker.exists() and code == EXIT_PROBLEMS and "error: report hook" in out  # a failed hook fails the loop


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


def test_the_first_report_of_a_loop_covers_the_last_day_and_counts_states_per_lane(root):
    (root / "trefoil.toml").write_text(CONFIG + "\n[report]\nevery_minutes = 60\n", encoding="utf-8")
    cli = Cli(root)
    for task_id in range(1, 41):  # finished weeks ago
        add(cli, task_id, f"old{task_id}", f"Old.\n{TIME_BOX}\n", status="Done")
        cli.pueue.tasks[task_id]["ended"] = cli.clock() - timedelta(days=20)
    add(cli, 41, "recent", f"Recent.\n{TIME_BOX}\n", status="Done")
    add(cli, 42, "running", f"Run.\n{TIME_BOX}\n", status="Running", started=cli.clock())
    add(cli, 43, "paused", f"Paused.\n{TIME_BOX}\n", status="Paused", started=cli.clock())
    add(cli, 44, "waiting", f"Wait.\n{TIME_BOX}\n")
    state = root / ".trefoil" / "report_state.json"
    state.parent.mkdir()
    state.write_text('{"last": "2025-12-01T00:00:00+00:00"}\n', encoding="utf-8")  # a report made long ago
    code, _, err = cli("gov", "shadow", "--once")
    assert code == EXIT_OK, err
    (written,) = (root / ".trefoil" / "reports").glob("report-*.json")
    data = json.loads(written.read_text(encoding="utf-8"))
    assert [task["id"] for task in data["finished"]] == ["41"] and data["since"] == "2026-01-04T12:00:00+00:00"
    assert data["lanes"]["codex"] == {"running": 1, "paused": 1, "held": 0, "stashed": 1, "queued": 0, "scheduled": 0}
    assert "| codex | 1 | 1 | 0 | 1 | 0 |" in written.with_suffix(".md").read_text(encoding="utf-8")
    cli.clock.advance(minutes=5)
    code, out, _ = cli("report", "--json", "--no-deliver")  # later reports start at the previous one
    assert code == EXIT_OK and json.loads(out)["finished"] == [] and json.loads(out)["since"] == "2026-01-05T12:00:00+00:00"


def typed_code(prompt):
    """What the owner types: the confirmation line the prompt shows, one-time code included."""
    line = next(line for line in prompt.splitlines() if line.startswith("To confirm, type: "))
    return line[len("To confirm, type: "):]


def test_power_needs_the_typed_phrase_and_ends(cli):
    code, _, err = cli("power", "full", "--until", "2h")  # no terminal: a script or an agent's shell
    assert code == EXIT_USAGE and "interactive terminal" in err and CONFIRM_PHRASE not in err
    assert cli.prompts == []
    cli.terminal = True
    cli.typing = lambda prompt: CONFIRM_PHRASE  # the phrase from the help, without the code
    code, _, err = cli("power", "full", "--until", "2h")
    assert code == EXIT_USAGE and "did not match" in err and CONFIRM_PHRASE not in err
    cli.typing = typed_code
    code, out, _ = cli("power", "full", "--until", "2h")
    assert code == EXIT_OK and out.startswith("full power until")
    first, second = cli.prompts[0], cli.prompts[1]
    assert CONFIRM_PHRASE in first and typed_code(first) != typed_code(second)  # a new code every time
    code, out, _ = cli("power", "status", "--json")
    assert json.loads(out)["on"] is True
    code, out, _ = cli("power", "off")
    assert out.strip() == "full power is now off"
    code, out, _ = cli("power", "status")
    assert out.strip() == "full power is off"
    log = (cli.root / ".trefoil" / "power.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["event"] for line in log] == ["refused", "refused", "start", "stop"]


def test_power_full_is_capped_in_time(cli):
    cli.terminal, cli.typing = True, typed_code
    code, _, err = cli("power", "full", "--until", "9999h")
    assert code == EXIT_USAGE and "at most 24 h" in err
    (cli.root / "trefoil.toml").write_text(CONFIG + "\n[power]\nmax_hours = 2\n", encoding="utf-8")
    code, _, err = cli("power", "full", "--until", "3h")
    assert code == EXIT_USAGE and "at most 2 h" in err
    code, out, _ = cli("power", "full", "--until", "90m")
    assert code == EXIT_OK and out.startswith("full power until")
    (cli.root / "trefoil.toml").write_text(CONFIG + "\n[power]\nmax_hours = 0\n", encoding="utf-8")
    code, _, err = cli("power", "full", "--until", "1h")
    assert code == EXIT_USAGE and "max_hours must be a positive number" in err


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


def test_integration_tests_are_skipped_without_real_pueue(monkeypatch):
    import conftest

    class Item:
        def __init__(self, marked):
            self.marked, self.markers = marked, []

        def get_closest_marker(self, name):
            return object() if self.marked and name == "integration" else None

        def add_marker(self, marker):
            self.markers.append(marker)

    monkeypatch.delenv("TREFOIL_PUEUE_DIR", raising=False)
    plain, integration = Item(False), Item(True)
    conftest.pytest_collection_modifyitems(None, [plain, integration])
    assert plain.markers == [] and len(integration.markers) == 1
    assert "TREFOIL_PUEUE_DIR" in integration.markers[0].kwargs["reason"]

    monkeypatch.setenv("TREFOIL_PUEUE_DIR", "/nowhere")
    later = Item(True)
    conftest.pytest_collection_modifyitems(None, [later])
    assert later.markers == []


# -- review fixes -----------------------------------------------------------------------------------


def test_a_quick_folder_passes_brief_lint_and_a_hard_limit_is_refused(cli):
    (cli.root / "trefoil.toml").write_text(
        CONFIG + '\n[seats]\nexecutor = "codex"\n\n[policy]\nhard_limits = [{ name = "no-secrets", text = '
                 '"never share credentials", patterns = ["(?i)password dump"] }]\n', encoding="utf-8")
    code, _, err = cli("quick", "Tidy the install page.", "--area", "docs", "--lane", "codex", "--dir", "work/tidy",
                       "--why", "New users stop at step 3 (issue 12).")
    assert code == EXIT_OK, err
    task = cli.root / "work" / "tidy" / "TASK.md"
    text = task.read_text(encoding="utf-8")
    assert "## Why\n\nNew users stop at step 3 (issue 12)." in text and "## Your call" in text and "blocked: <why>" in text
    assert "- never share credentials" in text  # the hard-limits block travels with the brief
    code, out, _ = cli("lint", str(task), "--seat", "executor")
    assert code == EXIT_OK and "0 error(s)" in out
    code, _, err = cli("quick", "Prepare a password dump of the test box.", "--area", "docs", "--lane", "codex",
                       "--dir", "work/bad")
    assert code == EXIT_USAGE and "hard limit 'no-secrets'" in err and not (cli.root / "work" / "bad").exists()


def test_quick_refuses_a_brief_with_lint_errors_unless_forced(cli):
    code, _, err = cli("quick", "Fix the {component} page.", "--area", "docs", "--lane", "codex", "--dir", "work/ph")
    assert code == EXIT_USAGE and "TASK.md lint error TF07" in err and not (cli.root / "work" / "ph").exists()
    code, _, err = cli("quick", "Fix the {component} page.", "--area", "docs", "--lane", "codex", "--dir", "work/ph",
                       "--force")
    assert code == EXIT_OK and "lint error TF07" in err and (cli.root / "work" / "ph" / "TASK.md").is_file()


def test_lint_reads_the_write_list_next_to_the_brief(cli):
    (cli.root / "trefoil.toml").write_text(CONFIG + '\n[seats]\nexecutor = "codex"\n', encoding="utf-8")
    code, _, err = cli("quick", "Tidy the install page.", "--area", "docs", "--lane", "codex", "--dir", "work/tidy",
                       "--why", "New users stop at step 3 (issue 12).")
    assert code == EXIT_OK, err
    task = cli.root / "work" / "tidy" / "TASK.md"
    (cli.root / "reports").mkdir()
    (cli.root / "reports" / "old.md").write_text("old\n", encoding="utf-8")
    task.write_text(task.read_text(encoding="utf-8").replace(
        "## Done when\n\n", "## Done when\n\n- Proof: `reports/install-check.md` lists every step that was tried\n"), encoding="utf-8")
    code, out, _ = cli("lint", str(task), "--seat", "executor")
    assert code == EXIT_PROBLEMS and "TF08" in out and "the brief writes reports/install-check.md" in out
    allowed = cli.root / "work" / "tidy" / "ALLOWED_WRITES.txt"
    allowed.write_text(allowed.read_text(encoding="utf-8") + "# proof files\nreports/**\n", encoding="utf-8")
    code, out, _ = cli("lint", str(task), "--seat", "executor")
    assert code == EXIT_OK and "TF08" not in out
    allowed.unlink()  # no write list: nothing to compare
    code, out, _ = cli("lint", str(task), "--seat", "executor")
    assert code == EXIT_OK and "TF08" not in out


def test_gov_output_survives_a_narrow_console_encoding(root):
    import io

    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    cli = Cli(root)
    cli.pueue.add(1, folder=task_folder(root, "t", f"Do it.\n{TIME_BOX}\n", "\u9ad8"), root=root)  # EFFORT.txt: a CJK word
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="cp1252")  # a redirected stdout on a Windows code page
    services = Services(backend=lambda config: FakeBackend(IDLE), adapters=lambda config: {}, clock=cli.clock,
                        out=out, err=out, pueue_run=cli.pueue, sleep=cli.sleep)
    assert main(["--project", str(root), "gov", "run", "--once"], services) == EXIT_OK
    out.flush()
    assert "\\u9ad8" in raw.getvalue().decode("cp1252")  # written as an escape, not a crash


def test_an_unwritable_report_folder_does_not_stop_the_governor(root):
    (root / "trefoil.toml").write_text(CONFIG + '\n[report]\nevery_minutes = 60\ndir = "reports"\n', encoding="utf-8")
    (root / "reports").write_text("a file where the report folder should be\n", encoding="utf-8")
    cli = Cli(root)
    cli.pueue.add(1, folder=task_folder(root, "t", f"Do it.\n{TIME_BOX}\n", "low"), root=root)
    code, out, _ = cli("gov", "run", "--ticks", "3", "--interval", "30")
    assert code == EXIT_PROBLEMS and "error: the periodic report could not be written" in out
    assert cli.sleeps == [30, 30]  # it kept ticking


@pytest.mark.parametrize("every, expected", [(1, 3), (0, 0)])
def test_gov_writes_a_report_every_so_many_minutes(root, every, expected):
    (root / "trefoil.toml").write_text(CONFIG + f"\n[report]\nevery_minutes = {every}\n", encoding="utf-8")
    cli = Cli(root)
    add(cli, 1, "a", f"Fix it.\n{TIME_BOX}\n")
    code, _, err = cli("gov", "shadow", "--ticks", "5", "--interval", "30")
    assert code == EXIT_OK, err
    reports = list((root / ".trefoil" / "reports").glob("report-*.md")) if expected else []
    assert len(reports) == expected
    if not expected:
        assert not (root / ".trefoil" / "reports").exists()
