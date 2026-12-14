"""The canary commands, called in-process with recorded answers and with fake agents."""

import json
from pathlib import Path

import pytest

from trefoil.adapters import FakeAdapter
from trefoil.adapters.base import RunResult
from trefoil.cli import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE, Services, main
from trefoil.hardware import FakeBackend
from trefoil.hardware.fake import IDLE

from conftest import Capture, ManualClock

FIXTURES = Path(__file__).parent / "fixtures" / "canary"
BASELINE = str(FIXTURES / "answers-baseline.json")
REGRESSED = str(FIXTURES / "answers-regressed.json")
GOOD = {
    "Design an adaptive opponent": {"base_effort": 0.3, "gain": 4, "key_round_effort": 0.95, "window": 20},
    "Design the drop-rate curve": {"base_rate": 0.009, "soft_pity_start": 62, "ramp": 0.08, "hard_pity": 80},
    "Design the update schedule": {"k_initial": 80, "k_final": 12, "settle_games": 30},
}


def good_agent(request):
    for opening, answer in GOOD.items():
        if request.prompt.startswith(opening):
            return "My answer:\n" + json.dumps(answer)
    raise AssertionError("unexpected prompt")


class Cli:
    def __init__(self, root, behavior=good_agent, installed=True):
        self.root = root
        self.clock = ManualClock()
        self.adapters = {name: FakeAdapter(name, behavior, installed=installed) for name in ("claude", "codex", "gemini")}

    def __call__(self, *argv):
        capture = Capture()
        services = Services(
            backend=lambda config: FakeBackend(IDLE),
            adapters=lambda config: self.adapters,
            clock=self.clock,
            out=capture.out,
            err=capture.err,
        )
        code = main(["--project", str(self.root), *argv], services)
        self.clock.advance(minutes=1)
        return code, capture.out.getvalue(), capture.err.getvalue()


@pytest.fixture
def cli(root):
    return Cli(root)


def test_list_and_show(cli):
    code, out, _ = cli("canary", "list")
    assert code == EXIT_OK
    assert [line.split()[0] for line in out.splitlines()] == ["adaptive-opponent", "pity-curve", "rating-schedule"]
    code, out, _ = cli("canary", "show", "pity-curve")
    assert code == EXIT_OK and out.startswith("Design the drop-rate curve") and '"hard_pity": whole number from 1 to 200' in out
    code, _, err = cli("canary", "show", "nope")
    assert code == EXIT_USAGE and "unknown canary task 'nope'" in err


def test_definition_of_done_report_with_confidence_intervals_from_recorded_outputs(cli):
    code, out, err = cli("canary", "score", BASELINE)
    assert (code, err) == (EXIT_OK, "")
    lines = out.splitlines()
    assert lines[0] == "Mean score [95% confidence interval], latest run against the model's earlier runs:"
    assert lines[1] == "fixture-model-1"
    assert lines[2].startswith("  adaptive-opponent  0.") and "] (n=5)  history none  no history yet" in lines[2]
    report = json.loads(cli("canary", "report", "--json")[1])
    assert [line["task"] for line in report] == ["adaptive-opponent", "pity-curve", "rating-schedule"]
    for line in report:
        assert line["model"] == "fixture-model-1" and line["current"]["n"] == 5
        assert 0 <= line["current"]["low"] <= line["current"]["mean"] <= line["current"]["high"] <= 1


def test_a_real_drop_is_reported_as_a_regression_and_unchanged_tasks_are_not(cli):
    assert cli("canary", "score", BASELINE)[0] == EXIT_OK
    code, out, _ = cli("canary", "score", REGRESSED)
    assert code == EXIT_PROBLEMS
    by_task = {line.split()[0]: line for line in out.splitlines() if line.startswith("  ")}
    assert by_task["adaptive-opponent"].endswith("regression") and ", 1 invalid" in by_task["adaptive-opponent"]
    assert by_task["pity-curve"].endswith("no clear change")
    assert by_task["rating-schedule"].endswith("no clear change")
    assert "(n=5, 1 run(s))" in by_task["pity-curve"]
    assert cli("canary", "report")[0] == EXIT_PROBLEMS


def test_history_is_kept_per_model(cli):
    cli("canary", "score", BASELINE)
    cli("canary", "score", REGRESSED, "--model", "fixture-model-2")
    runs = json.loads(cli("canary", "history", "--json")[1])
    assert len(runs) == 6
    assert {run["model"] for run in runs} == {"fixture-model-1", "fixture-model-2"}
    assert runs[0]["settings"]["temperature"] == 1.0 and runs[0]["source"] == "recorded" and len(runs[0]["scores"]) == 5
    code, out, _ = cli("canary", "report", "--model", "fixture-model-2")
    assert code == EXIT_OK and "no history yet" in out and "fixture-model-1" not in out  # another model's scores are not its history
    code, out, _ = cli("canary", "history", "--model", "fixture-model-2", "--task", "pity-curve")
    assert len(out.splitlines()) == 1 and "fixture-model-2  pity-curve  recorded" in out


def test_run_asks_the_lane_n_times_per_task_and_records_model_and_settings(cli, root):
    code, out, err = cli("canary", "run", "--lane", "codex", "--samples", "3", "--model", "fixture-codex-model")
    assert (code, err) == (EXIT_OK, "")
    adapter = cli.adapters["codex"]
    assert len(adapter.requests) == 9 and "[9/9]" in out
    assert all(request.cwd != root and root not in request.cwd.parents for request in adapter.requests)  # scratch folders, not the project
    assert "fixture-codex-model" in out and "(n=3)" in out
    runs = json.loads(cli("canary", "history", "--json")[1])
    assert [(run["model"], run["source"], run["settings"]) for run in runs] == [
        ("fixture-codex-model", "lane", {"adapter": "codex", "lane": "codex", "samples": 3})
    ] * 3


def test_run_can_be_limited_to_one_task(cli):
    code, out, _ = cli("canary", "run", "--lane", "claude", "--task", "pity-curve", "--samples", "2")
    assert code == EXIT_OK and len(cli.adapters["claude"].requests) == 2
    assert "pity-curve" in out and "rating-schedule" not in out


def test_a_failed_agent_run_records_nothing(root):
    cli = Cli(root, behavior=lambda request: RunResult(exit_code=1, error="quota exhausted"))
    code, out, err = cli("canary", "run", "--lane", "claude", "--samples", "2")
    assert code == EXIT_PROBLEMS
    assert "adaptive-opponent: the agent run failed (quota exhausted); nothing was recorded for this task" in err
    assert "No canary runs recorded yet." in out


def test_run_refuses_unknown_lanes_and_missing_clis(root, cli):
    code, _, err = cli("canary", "run", "--lane", "nope")
    assert code == EXIT_USAGE and "unknown lane 'nope'" in err
    missing = Cli(root, installed=False)
    code, _, err = missing("canary", "run", "--lane", "gemini")
    assert code == EXIT_PROBLEMS and "was not found; nothing was run" in err


def test_score_rejects_files_it_cannot_use(cli, root):
    def write(document):
        path = root / "answers.json"
        path.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
        return str(path)

    for document, problem in (
        ("not json", "cannot read recorded answers"),
        ({"model": "m", "answers": {}}, '"answers" must map task ids to lists of answers'),
        ({"model": "m", "answers": {"nope": ["{}"]}}, "unknown canary task 'nope'"),
        ({"model": "m", "answers": {"pity-curve": []}}, '"pity-curve" must be a non-empty list'),
        ({"answers": {"pity-curve": ["{}"]}}, "a model identifier is needed"),
    ):
        code, _, err = cli("canary", "score", write(document))
        assert code == EXIT_USAGE and problem in err
    assert "No canary runs recorded yet." in cli("canary", "report")[1]


def test_tag_and_reset_leave_history_intact(cli):
    cli("canary", "score", BASELINE)
    args = ("canary", "baseline", "--model", "fixture-model-1")
    assert cli(*args, "--tag", "release")[0] == 0
    cli("canary", "score", REGRESSED)
    cli("canary", "score", REGRESSED)
    assert json.loads(cli("canary", "report", "--json")[1])[0]["history"]["runs"] == 1
    assert cli(*args, "--reset")[0] == 0
    assert json.loads(cli("canary", "report", "--json")[1]) == []
    assert len(json.loads(cli("canary", "history", "--json")[1])) == 9


def test_live_call_confirmation_precedes_launch_and_scratch_is_git(root, monkeypatch):
    from trefoil.cli import _Context
    calls = []
    def inspect(request):
        assert (request.cwd / ".git").is_dir() and root not in request.cwd.parents
        calls.append(request.cwd)
        return good_agent(request)

    class Stub:
        def find(self):
            return "stub"
        def run(self, request):
            return RunResult(exit_code=0, final_text=inspect(request))

    cli = Cli(root)
    cli.adapters["codex"] = Stub()
    questions = []
    monkeypatch.setattr(_Context, "confirm", lambda self, q: questions.append(q) or False)
    assert cli("canary", "run", "--lane", "codex")[0] == EXIT_PROBLEMS
    assert "15 canary calls" in questions[0] and not calls
    assert cli("canary", "run", "--lane", "codex", "--samples", "1")[0] == 0
    assert len(calls) == 3 and all(not p.exists() for p in calls)
