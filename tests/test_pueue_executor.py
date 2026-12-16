import inspect
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import trefoil.executors.pueue as pueue_module
from trefoil.executors import (
    DONE,
    LOCKED,
    PAUSED,
    QUEUED,
    RUNNING,
    STASHED,
    ExternalTask,
    GroupState,
    PueueClient,
    PueueError,
    parse_status,
)

FIXTURE = Path(__file__).parent / "fixtures" / "pueue" / "status_all_variants.json"


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


class FakeRun:
    """Stands in for ``subprocess.run``; nothing is executed."""

    def __init__(self, stdout="", returncode=0, stderr="", error=None):
        self.result = SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)
        self.error = error
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if self.error is not None:
            raise self.error
        return self.result


# -- parsing ---------------------------------------------------------------------


def test_every_status_variant_and_result_is_parsed():
    tasks, groups = parse_status(FIXTURE.read_text(encoding="utf-8"))
    by_id = {task.id: task for task in tasks}
    assert [task.id for task in tasks] == list(range(13))
    assert {task.id: task.status for task in tasks} == {
        0: DONE, 1: DONE, 2: DONE, 3: DONE, 4: DONE, 5: RUNNING, 6: PAUSED, 7: PAUSED,
        8: QUEUED, 9: STASHED, 10: STASHED, 11: LOCKED, 12: DONE,
    }
    assert [(by_id[i].result, by_id[i].exit_code) for i in (0, 1, 2, 3, 4, 12)] == [
        ("Success", None), ("Failed", 20), ("Killed", None), ("DependencyFailed", None),
        ("FailedToSpawn", None), ("Errored", None),
    ]
    assert by_id[0].succeeded and not by_id[1].succeeded
    assert by_id[1].describe() == "Done (Failed, exit 20)" and by_id[5].describe() == "Running"
    assert by_id[4].detail == "program not found"
    # timestamps: nanoseconds trimmed, offsets converted to UTC
    assert by_id[5].start == utc(2026, 1, 5, 11, 30, 0, 987654)
    assert by_id[0].created_at == utc(2026, 1, 5, 9, 0, 0, 123456)
    assert by_id[6].start == utc(2026, 1, 5, 11, 31) and by_id[7].start is None
    assert by_id[9].enqueue_at is None and by_id[10].enqueue_at == utc(2026, 1, 5, 15, 0)
    assert by_id[8].dependencies == (5,) and by_id[8].priority == 2 and by_id[8].label == "theta"
    assert by_id[2].label is None and by_id[5].path == "/projects/example"
    assert by_id[5].original_command == "python agent.py --task-dir work/epsilon"
    assert groups == {
        "default": GroupState("Running", 1),
        "agents": GroupState("Running", 3),
        "heavy": GroupState("Paused", 0),
    }


def test_environment_variables_are_dropped_while_parsing():
    tasks, _ = parse_status(FIXTURE.read_text(encoding="utf-8"))
    assert "envs" not in ExternalTask.__dataclass_fields__
    assert all("synthetic-secret-value" not in repr(task) for task in tasks)


def test_older_status_shapes_are_understood():
    text = json.dumps({
        "tasks": {
            "0": {"id": 0, "group": "default", "status": {"Done": "Success"}, "start": "2026-01-05T10:00:00Z",
                  "end": "2026-01-05T10:05:00Z"},
            "1": {"id": 1, "group": "default", "status": {"Done": {"Failed": 2}}},
            "2": {"id": 2, "group": "default", "status": "Queued"},
            "3": {"id": 3, "group": "default", "status": "Running", "start": "2026-01-05T10:00:00+00:00"},
        },
        "groups": {"default": "Running"},
    })
    tasks, groups = parse_status(text)
    assert [(task.status, task.result, task.exit_code) for task in tasks] == [
        (DONE, "Success", None), (DONE, "Failed", 2), (QUEUED, None, None), (RUNNING, None, None),
    ]
    assert tasks[0].start == utc(2026, 1, 5, 10) and tasks[3].start == utc(2026, 1, 5, 10)
    assert groups == {"default": GroupState("Running", None)}


def test_unreadable_output_lists_every_problem():
    text = json.dumps({
        "tasks": {
            "0": {"id": "zero", "group": "default", "status": "Queued"},
            "1": {"id": 1, "group": "default", "status": "Sleeping"},
            "2": {"id": 2, "group": "default", "status": "Queued", "dependencies": ["x"], "created_at": "yesterday"},
        },
        "groups": {"default": {"status": "Running", "parallel_tasks": -1}},
    })
    with pytest.raises(PueueError) as caught:
        parse_status(text)
    assert caught.value.problems == [
        "task 0 has no usable id",
        "task 1 has an unknown status 'Sleeping'",
        "task 2 dependencies must be a list of task ids",
        "task 2 created_at is not a timestamp: 'yesterday'",
        "group default parallel_tasks must be a whole number",
    ]
    with pytest.raises(PueueError, match="not JSON"):
        parse_status("Error: connection refused")


# -- the client ---------------------------------------------------------------------


def test_status_and_groups_come_from_one_json_call_with_the_config_path(tmp_path):
    run = FakeRun(FIXTURE.read_text(encoding="utf-8"))
    config_file = tmp_path / "pueue.yml"
    client = PueueClient("pueue-test", config_path=config_file, env={"PATH": "x"}, run=run)
    tasks = client.status()
    groups = client.groups()
    assert len(tasks) == 13 and groups["agents"].parallel == 3
    argv, kwargs = run.calls[0]
    assert argv == ["pueue-test", "status", "--json"]
    assert kwargs["env"] == {"PATH": "x", "PUEUE_CONFIG_PATH": str(config_file)}
    assert kwargs["capture_output"] and kwargs["text"] and kwargs["check"] is False
    assert kwargs["timeout"] == 30.0 and kwargs["encoding"] == "utf-8"
    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_without_config_path_or_env_the_environment_is_inherited():
    run = FakeRun("{}")
    PueueClient(run=run).status()
    assert run.calls[0][0][0] == "pueue" and run.calls[0][1]["env"] is None


def test_release_actions_issue_exactly_these_commands():
    run = FakeRun("17\n")
    client = PueueClient("pueue", run=run)
    client.enqueue(3)
    client.start(4)
    client.stash(5)
    client.set_parallel("agents", 2)
    new_id = client.add_stashed("python agent.py --task-dir work/new", "agents", "new-task", after=[3, 4])
    client.add_stashed("echo hi", "default", "plain", working_directory="/projects/example")
    assert new_id == 17
    assert [argv[1:] for argv, _ in run.calls] == [
        ["enqueue", "3"],
        ["start", "4"],
        ["stash", "5"],
        ["parallel", "--group", "agents", "2"],
        ["add", "--stashed", "--print-task-id", "--group", "agents", "--label", "new-task", "--after", "3", "4",
         "--", "python agent.py --task-dir work/new"],
        ["add", "--stashed", "--print-task-id", "--group", "default", "--label", "plain",
         "--working-directory", "/projects/example", "--", "echo hi"],
    ]


@pytest.mark.parametrize(
    ("call", "message"),
    [
        (lambda client: client.enqueue(-1), "task id"),
        (lambda client: client.start(True), "task id"),
        (lambda client: client.set_parallel("agents", 0), "pueue reads 0 as no limit"),
        (lambda client: client.set_parallel("--all", 1), "group must be a group name"),
        (lambda client: client.add_stashed("", "agents", "x"), "command"),
        (lambda client: client.add_stashed("echo", "agents", " "), "label"),
    ],
)
def test_bad_arguments_are_refused_before_anything_runs(call, message):
    run = FakeRun()
    with pytest.raises(ValueError, match=message):
        call(PueueClient(run=run))
    assert run.calls == []


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        (FakeRun(error=FileNotFoundError("pueue")), "pueue not found"),
        (FakeRun(error=subprocess.TimeoutExpired("pueue", 30)), "did not answer within 30 s"),
        (FakeRun(error=PermissionError("denied")), "could not run: denied"),
        (FakeRun(returncode=1, stderr="\nError: Couldn't connect to daemon\n"), "exit code 1: Error: Couldn't connect"),
        # pueue 4: a bare heading, the cause on the next lines (audit 2, e)
        (FakeRun(returncode=1, stderr="Error:\n   0: Couldn't find config file at ../cfg/pueue.yml\n"),
         "exit code 1: Error: Couldn't find config file at ../cfg/pueue.yml$"),
        (FakeRun(returncode=1, stderr="Error:\n   0: Failed to connect\n   1: os error 10061\n\nLocation:\n   src.rs:1\n"),
         "exit code 1: Error: Failed to connect: os error 10061$"),
    ],
)
def test_every_failure_becomes_a_pueue_error(run, expected):
    with pytest.raises(PueueError, match=expected):
        PueueClient(run=run).enqueue(1)


def test_add_without_a_printed_id_is_an_error():
    with pytest.raises(PueueError, match="instead of a task id"):
        PueueClient(run=FakeRun("New task added\n")).add_stashed("echo", "default", "x")


def test_the_client_has_no_way_to_pause_kill_or_remove_a_task():
    forbidden = ("pause", "kill", "remove", "reset", "restart", "clean", "send", "signal", "shutdown", "edit", "switch")
    names = [name.lower() for name in dir(PueueClient)]
    assert not [name for name in names for word in forbidden if word in name]
    source = inspect.getsource(pueue_module)
    called = {args.split(",")[0].strip().strip('"') for args in re.findall(r"self\._call\(([^)]*)\)", source)}
    assert called == {"status", "log", "enqueue", "start", "stash", "parallel", "*args"}  # log and status only read


def test_log_returns_the_tail_of_a_task_output():
    output = "\n".join(f"line {n}" for n in range(1, 8))
    run = FakeRun(json.dumps({"4": {"task": {"id": 4}, "output": output}}))
    assert PueueClient(run=run).log(4, lines=3) == "line 5\nline 6\nline 7"
    assert run.calls[-1][0][1:] == ["log", "4", "--json", "--lines", "3"]
    assert PueueClient(run=FakeRun("plain text\nlast\n")).log(4, lines=1) == "last"
    assert PueueClient(run=FakeRun(json.dumps({"4": {"task": {"id": 4}}}))).log(4) == ""
    with pytest.raises(ValueError):
        PueueClient(run=FakeRun("")).log(4, lines=0)
