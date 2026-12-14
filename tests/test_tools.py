"""Running a tool and replaying it against its recorded runs."""

import copy
import sys
from pathlib import Path

import pytest

from trefoil.crystallizer.mining import mine
from trefoil.crystallizer.tools import (
    RecordingExecutor,
    SubprocessExecutor,
    ToolInputError,
    render,
    replay,
    run_tool,
    validate_inputs,
)
from trefoil.crystallizer.transcripts import read_sessions

FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"


@pytest.fixture
def sync():
    sessions, _ = read_sessions([FIXTURES])
    return {proposal.name: proposal.definition() for proposal in mine(sessions)}["git_fetch_checkout_pull"]


class Scripted:
    """An executor that answers from a table and remembers what it was asked to run."""

    def __init__(self, failing=()):
        self.ran = []
        self.failing = set(failing)

    def run(self, argv):
        self.ran.append(list(argv))
        return (1, "boom") if argv[1] in self.failing else (0, f"ok {argv[1]}")


def test_render_fills_inputs_into_every_step(sync):
    assert render(sync, {"checkout_arg": "main"}) == [
        ["git", "fetch", "origin"],
        ["git", "checkout", "main"],
        ["git", "pull", "origin", "main"],
    ]


def test_run_tool_runs_steps_in_order(sync):
    executor = Scripted()
    run = run_tool(sync, {"checkout_arg": "main"}, executor)
    assert run.ok
    assert executor.ran == render(sync, {"checkout_arg": "main"})
    assert "$ git checkout main" in run.text() and "[exit 0]" in run.text()


def test_run_tool_stops_at_the_first_failure(sync):
    executor = Scripted(failing={"checkout"})
    run = run_tool(sync, {"checkout_arg": "main"}, executor)
    assert not run.ok
    assert [argv[1] for argv in executor.ran] == ["fetch", "checkout"]
    assert "1 later step(s) were not run" in run.text()


@pytest.mark.parametrize(
    "arguments, problem",
    [
        ({}, "missing input 'checkout_arg'"),
        ({"checkout_arg": "main", "extra": "x"}, "unknown input 'extra'"),
        ({"checkout_arg": 5}, "must be a string"),
        ({"checkout_arg": ""}, "one non-empty line"),
        ({"checkout_arg": "main\nrm"}, "one non-empty line"),
        ({"checkout_arg": "--force"}, "may not start with '-'"),
    ],
)
def test_inputs_are_validated_before_anything_runs(sync, arguments, problem):
    executor = Scripted()
    with pytest.raises(ToolInputError, match=problem):
        run_tool(sync, arguments, executor)
    assert executor.ran == []


def test_an_input_with_a_flag_prefix_may_start_with_a_dash():
    definition = {
        "input_schema": {"type": "object", "properties": {"k": {"type": "string"}}, "required": ["k"]},
        "steps": [{"argv": ["pytest", {"param": "k", "prefix": "--deselect="}]}],
    }
    assert validate_inputs(definition, {"k": "-slow"}) == {"k": "-slow"}
    assert render(definition, {"k": "-slow"}) == [["pytest", "--deselect=-slow"]]


def test_replay_passes_on_the_recorded_runs_without_executing_anything(sync):
    result = replay(sync)
    assert result.passed and result.cases == 3 and result.problems == []


def test_replay_fails_when_a_step_no_longer_matches_the_recording(sync):
    changed = copy.deepcopy(sync)
    changed["steps"][2]["argv"][1] = "push"
    result = replay(changed)
    assert not result.passed
    assert "step 3: ran ['git', 'push', 'origin', 'feature/login']" in result.problems[0]


def test_replay_fails_when_a_recorded_step_is_never_run_or_inputs_are_refused(sync):
    shorter = copy.deepcopy(sync)
    shorter["steps"].pop()
    assert "recorded step(s) were never run" in replay(shorter).problems[0]
    refused = copy.deepcopy(sync)
    refused["replay"][0]["inputs"]["checkout_arg"] = "-b"
    assert "recorded inputs are not accepted" in replay(refused).problems[0]


def test_replay_needs_at_least_one_recorded_run(sync):
    empty = dict(sync, replay=[])
    assert replay(empty).problems == ["no recorded runs to replay"]


def test_recording_executor_reports_extra_commands():
    executor = RecordingExecutor([{"argv": ["ls"], "exit_code": 0, "output": "a"}])
    assert executor.run(["ls"]) == (0, "a")
    assert executor.run(["ls"]) == (1, "")
    assert executor.problems == ["ran an extra command: ['ls']"]


# -- real child processes (the Python interpreter itself, nothing else) --------------------


def test_subprocess_executor_runs_a_child_in_the_project_root(tmp_path):
    executor = SubprocessExecutor(tmp_path)
    code, output = executor.run([sys.executable, "-c", "import os; print(os.path.basename(os.getcwd()))"])
    assert (code, output.strip()) == (0, tmp_path.name)


def test_subprocess_executor_reports_exit_codes_missing_programs_and_timeouts(tmp_path):
    executor = SubprocessExecutor(tmp_path, timeout=0.5)
    assert executor.run([sys.executable, "-c", "import sys; print('bad'); sys.exit(3)"])[0] == 3
    assert executor.run(["trefoil-fixture-no-such-program"]) == (127, "trefoil-fixture-no-such-program: not found on PATH")
    assert executor.run([sys.executable, "-c", "import time; time.sleep(30)"])[0] == 124


def test_subprocess_executor_never_uses_a_shell(tmp_path):
    executor = SubprocessExecutor(tmp_path)
    code, output = executor.run([sys.executable, "-c", "import sys; print(sys.argv[1])", "a && echo injected > pwned.txt"])
    assert (code, output.strip()) == (0, "a && echo injected > pwned.txt")
    assert not (tmp_path / "pwned.txt").exists()


def test_real_pipeline_never_interprets_an_input_as_an_operator(root):
    definition = {"input_schema": {"properties": {"arg": {}}}, "steps": [{"argv": [
        sys.executable, "-c", "import sys; print(sys.argv[1])", {"param": "arg"}, "|",
        sys.executable, "-c", "import sys; print(sys.stdin.read().strip() + ' read')"]}]}
    result = run_tool(definition, {"arg": "|"}, SubprocessExecutor(root))
    assert result.ok and result.steps[0].output.strip() == "| read"
