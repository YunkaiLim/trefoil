"""A small client for a pueue queue that Trefoil governs but does not own (D33).

It reads ``pueue status --json`` and a task's ``pueue log``, and sends release
commands only: ``enqueue``, ``start`` (resume or start by id), ``stash``, ``parallel``
and ``add --stashed`` or ``add --delay`` (D41).
There is deliberately no method that pauses, kills, removes, resets or signals a
task (D35): the governor only decides when work may start, never stops it.

Every call goes through the injected ``run`` (the signature of ``subprocess.run``),
so tests pass a fake and nothing real is ever started.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, NamedTuple

STASHED = "Stashed"
QUEUED = "Queued"
RUNNING = "Running"
PAUSED = "Paused"
DONE = "Done"
LOCKED = "Locked"
STATUSES = (STASHED, QUEUED, RUNNING, PAUSED, DONE, LOCKED)
SUCCESS = "Success"
RESULTS = (SUCCESS, "Failed", "FailedToSpawn", "Killed", "Errored", "DependencyFailed")

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console window flashing up on Windows
_EXTRA_DIGITS = re.compile(r"(\.\d{6})\d+")  # pueue writes nanoseconds; datetime keeps microseconds


class PueueError(RuntimeError):
    """A pueue call failed or its output could not be read. Lists every problem found."""

    def __init__(self, problems: Sequence[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class ExternalTask:
    """One task of the external queue, as the governor sees it.

    Environment variables are dropped while parsing: they may hold secrets and the
    governor never needs them."""

    id: int
    group: str
    status: str  # one of STATUSES
    command: str = ""
    original_command: str = ""
    path: str = ""  # the task's working directory
    label: str | None = None
    dependencies: tuple[int, ...] = ()
    priority: int = 0
    created_at: datetime | None = None
    enqueued_at: datetime | None = None
    enqueue_at: datetime | None = None  # a stashed task the queue itself will enqueue at this time
    start: datetime | None = None
    end: datetime | None = None
    result: str | None = None  # Done only: one of RESULTS
    exit_code: int | None = None  # Done with Failed(n)
    detail: str = ""  # FailedToSpawn message

    @property
    def succeeded(self) -> bool:
        return self.status == DONE and self.result == SUCCESS

    def describe(self) -> str:
        """``Running``, ``Done (Failed, exit 1)`` and so on."""
        if self.status != DONE:
            return self.status
        if self.result is None:
            return "Done"
        if self.exit_code is not None:
            return f"Done ({self.result}, exit {self.exit_code})"
        return f"Done ({self.result})"


class GroupState(NamedTuple):
    status: str  # Running | Paused | Reset
    parallel: int | None  # pueue's parallel_tasks; 0 means no limit, None when not reported


def parse_status(text: str) -> tuple[list[ExternalTask], dict[str, GroupState]]:
    """Read the output of ``pueue status --json``. Raises ``PueueError`` listing every problem,
    because a task the governor cannot read is a task it cannot count."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise PueueError([f"pueue status output is not JSON: {exc}"]) from exc
    if not isinstance(data, Mapping):
        raise PueueError(["pueue status output is not a JSON object"])
    problems: list[str] = []
    raw_tasks = data.get("tasks", {})
    if isinstance(raw_tasks, Mapping):
        items = list(raw_tasks.items())
    elif isinstance(raw_tasks, list):
        items = [(str(index), raw) for index, raw in enumerate(raw_tasks)]
    else:
        problems.append("'tasks' must be an object")
        items = []
    tasks = [task for key, raw in items if (task := _task(str(key), raw, problems)) is not None]
    groups: dict[str, GroupState] = {}
    raw_groups = data.get("groups", {})
    if not isinstance(raw_groups, Mapping):
        problems.append("'groups' must be an object")
        raw_groups = {}
    for name, raw in raw_groups.items():
        state = _group(str(name), raw, problems)
        if state is not None:
            groups[str(name)] = state
    if problems:
        raise PueueError(problems)
    tasks.sort(key=lambda task: task.id)
    return tasks, groups


class PueueClient:
    """Reads and releases tasks of one pueue daemon.

    ``config_path`` sets ``PUEUE_CONFIG_PATH`` for every call (on top of ``env``, or the
    current environment). ``run`` has the signature of ``subprocess.run``."""

    def __init__(
        self,
        exe: str = "pueue",
        config_path: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        run: Callable[..., Any] = subprocess.run,
        timeout_s: float = 30.0,
    ):
        self.exe = str(exe)
        self.config_path = config_path
        self._env = env
        self._run = run
        self.timeout_s = timeout_s

    @property
    def env(self) -> dict[str, str] | None:
        """The environment passed to pueue, or ``None`` to inherit Trefoil's own."""
        if self.config_path is None:
            return None if self._env is None else dict(self._env)
        env = dict(os.environ if self._env is None else self._env)
        env["PUEUE_CONFIG_PATH"] = os.fspath(self.config_path)
        return env

    # -- reading -----------------------------------------------------------

    def read(self) -> tuple[list[ExternalTask], dict[str, GroupState]]:
        """Tasks and groups from one ``pueue status --json`` call."""
        return parse_status(self._call("status", "--json"))

    def status(self) -> list[ExternalTask]:
        return self.read()[0]

    def groups(self) -> dict[str, GroupState]:
        """Group name -> ``(status, parallel)``."""
        return self.read()[1]

    def log(self, task_id: int, lines: int = 200) -> str:
        """The last ``lines`` lines a task printed, from ``pueue log <id> --json --lines N``.
        Read-only. Output that is not the expected JSON is returned as it is."""
        if not isinstance(lines, int) or isinstance(lines, bool) or lines < 1:
            raise ValueError("lines must be a whole number of 1 or more")
        text = self._call("log", _task_id(task_id), "--json", "--lines", str(lines))
        try:
            data = json.loads(text)
        except ValueError:
            return _tail(text, lines)
        entry = data.get(str(task_id), next(iter(data.values()), None)) if isinstance(data, Mapping) and data else data
        if isinstance(entry, Mapping):
            entry = entry.get("output", "")
        return _tail(entry, lines) if isinstance(entry, str) else ""

    # -- release actions (the only writes) ------------------------------------

    def enqueue(self, task_id: int) -> None:
        """Release a stashed task: the queue starts it when its group has a free slot."""
        self._call("enqueue", _task_id(task_id))

    def start(self, task_id: int) -> None:
        """Resume a paused task, or start a queued one now (pueue ignores the group's
        parallel limit here, so the governor checks it first)."""
        self._call("start", _task_id(task_id))

    def stash(self, task_id: int) -> None:
        """Hold a queued task so the queue cannot start it without the governor."""
        self._call("stash", _task_id(task_id))

    def set_parallel(self, group: str, n: int) -> None:
        """Set how many tasks of ``group`` may run at once. Running tasks are not touched."""
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise ValueError("parallel must be a whole number of 1 or more (pueue reads 0 as no limit)")
        self._call("parallel", "--group", _group_name(group), str(n))

    def add_stashed(
        self,
        command: str,
        group: str,
        label: str,
        after: Sequence[int] = (),
        working_directory: str | os.PathLike[str] | None = None,
        *,
        delay_seconds: int | None = None,
    ) -> int:
        """Submit stashed work. With a delay, pueue enqueues it at expiry. Returns its id."""
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty string")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("label must be a non-empty string")
        if delay_seconds is not None and (not _is_int(delay_seconds) or delay_seconds < 1):
            raise ValueError("delay_seconds must be a positive integer")
        wait = ["--stashed"] if delay_seconds is None else ["--delay", str(delay_seconds)]
        args = ["add", *wait, "--print-task-id", "--group", _group_name(group), "--label", label.strip()]
        if working_directory is not None:
            args += ["--working-directory", os.fspath(working_directory)]
        if after:
            args += ["--after", *(_task_id(item) for item in after)]
        output = self._call(*args, "--", command)
        text = output.strip()
        if not text.isdigit():
            raise PueueError([f"pueue add printed {text[:80]!r} instead of a task id"])
        return int(text)

    # -- plumbing ------------------------------------------------------------

    def argv(self, *args: str) -> list[str]:
        return [self.exe, *args]

    def _call(self, *args: str) -> str:
        argv = self.argv(*args)
        try:
            completed = self._run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_s,
                check=False,
                env=self.env,
                creationflags=_NO_WINDOW,
            )
        except FileNotFoundError as exc:
            raise PueueError([f"{self.exe} not found"]) from exc
        except subprocess.TimeoutExpired as exc:
            raise PueueError([f"{' '.join(argv[:2])} did not answer within {self.timeout_s:g} s"]) from exc
        except OSError as exc:
            raise PueueError([f"{' '.join(argv[:2])} could not run: {exc}"]) from exc
        if completed.returncode != 0:
            detail = _error_detail(completed.stderr) or _error_detail(completed.stdout) or "no output"
            raise PueueError([f"{' '.join(argv[1:3])} failed with exit code {completed.returncode}: {detail}"])
        return completed.stdout or ""


# -- parsing helpers -----------------------------------------------------------


def _task(key: str, raw: Any, problems: list[str]) -> ExternalTask | None:
    where = f"task {key}"
    if not isinstance(raw, Mapping):
        problems.append(f"{where} is not an object")
        return None
    before = len(problems)
    task_id = raw.get("id", int(key) if key.isdigit() else None)
    if not _is_int(task_id) or task_id < 0:
        problems.append(f"{where} has no usable id")
    group = raw.get("group", "default")
    if not isinstance(group, str) or not group:
        problems.append(f"{where} group must be a name")
    status, details = _status(raw.get("status"), where, problems)
    texts = {}
    for key_name in ("command", "original_command", "path"):
        value = raw.get(key_name, "")
        if value is None:
            value = ""
        if not isinstance(value, str):
            problems.append(f"{where} {key_name} must be text")
            value = ""
        texts[key_name] = value
    label = raw.get("label")
    if label is not None and not isinstance(label, str):
        problems.append(f"{where} label must be text")
    dependencies = raw.get("dependencies") or []
    if not isinstance(dependencies, list) or not all(_is_int(item) and item >= 0 for item in dependencies):
        problems.append(f"{where} dependencies must be a list of task ids")
        dependencies = []
    priority = raw.get("priority", 0)
    if priority is None:
        priority = 0
    if not _is_int(priority):
        problems.append(f"{where} priority must be a whole number")

    def moment(name: str) -> datetime | None:
        value = details.get(name, raw.get(name))
        return _moment(value, f"{where} {name}", problems)

    created_at = _moment(raw.get("created_at"), f"{where} created_at", problems)
    enqueued_at, enqueue_at, start, end = moment("enqueued_at"), moment("enqueue_at"), moment("start"), moment("end")
    result = exit_code = None
    detail = ""
    if status == DONE:
        result, exit_code, detail = _result(details.get("result", raw.get("result")), where, problems)
    if len(problems) > before:
        return None
    return ExternalTask(
        id=task_id,
        group=group,
        status=status,
        command=texts["command"],
        original_command=texts["original_command"] or texts["command"],
        path=texts["path"],
        label=label or None,
        dependencies=tuple(dependencies),
        priority=priority,
        created_at=created_at,
        enqueued_at=enqueued_at,
        enqueue_at=enqueue_at if status == STASHED else None,
        start=start,
        end=end,
        result=result,
        exit_code=exit_code,
        detail=detail,
    )


def _status(raw: Any, where: str, problems: list[str]) -> tuple[str, Mapping[str, Any]]:
    """``"Queued"`` or ``{"Queued": {...}}``. An old ``{"Done": "Success"}`` keeps its result."""
    if isinstance(raw, str):
        name, value = raw, {}
    elif isinstance(raw, Mapping) and len(raw) == 1:
        (name, value), = raw.items()
    else:
        problems.append(f"{where} has no readable status")
        return "", {}
    if name not in STATUSES:
        problems.append(f"{where} has an unknown status {name!r}")
        return "", {}
    if value is None:
        value = {}
    if name == DONE and not (isinstance(value, Mapping) and ("result" in value or "end" in value or "start" in value)):
        value = {"result": value}  # the older form: Done carries the result itself
    if not isinstance(value, Mapping):
        problems.append(f"{where} status {name} has unreadable details")
        return name, {}
    return name, value


def _result(raw: Any, where: str, problems: list[str]) -> tuple[str | None, int | None, str]:
    if raw is None or raw == {}:
        return None, None, ""
    if isinstance(raw, str):
        return raw, None, ""
    if isinstance(raw, Mapping) and len(raw) == 1:
        (name, value), = raw.items()
        if name == "Failed" and _is_int(value):
            return "Failed", value, ""
        if name == "FailedToSpawn":
            return "FailedToSpawn", None, str(value)
        if isinstance(name, str):
            return name, value if _is_int(value) else None, "" if _is_int(value) else str(value)
    problems.append(f"{where} has an unreadable result {raw!r}")
    return None, None, ""


def _group(name: str, raw: Any, problems: list[str]) -> GroupState | None:
    if isinstance(raw, str):
        return GroupState(raw, None)
    if not isinstance(raw, Mapping):
        problems.append(f"group {name} is not an object")
        return None
    status = raw.get("status", "Running")
    parallel = raw.get("parallel_tasks", raw.get("parallel"))
    if not isinstance(status, str):
        problems.append(f"group {name} status must be text")
        return None
    if parallel is not None and (not _is_int(parallel) or parallel < 0):
        problems.append(f"group {name} parallel_tasks must be a whole number")
        return None
    return GroupState(status, parallel)


def _moment(value: Any, where: str, problems: list[str]) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        problems.append(f"{where} must be a timestamp")
        return None
    text = _EXTRA_DIGITS.sub(r"\1", value.strip())
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        problems.append(f"{where} is not a timestamp: {value!r}")
        return None
    if moment.tzinfo is None:
        moment = moment.astimezone()  # pueue writes an offset; a bare time is taken as local time
    return moment.astimezone(timezone.utc)


def _task_id(value: Any) -> str:
    if not _is_int(value) or value < 0:
        raise ValueError(f"task id must be a whole number of 0 or more (got {value!r})")
    return str(value)


def _group_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or value.strip().startswith("-"):
        raise ValueError(f"group must be a group name (got {value!r})")
    return value.strip()


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _tail(text: str, lines: int) -> str:
    return "\n".join(text.splitlines()[-lines:])


_NUMBERED = re.compile(r"^\d+:\s*")


def _error_detail(text: str | None, causes: int = 2) -> str:
    """What went wrong, in one line. pueue 4 prints a bare ``Error:`` heading and the cause on
    the lines after it (``   0: Couldn't find config file at ...``, ``   1: ...``): the heading
    is joined with up to ``causes`` of those lines, without their numbers."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    first = lines[0]
    if not first.endswith(":") or len(first.split()) > 2:
        return first
    reasons = [_NUMBERED.sub("", line) for line in lines[1:1 + causes]]
    reasons = [reason for reason in reasons if reason and not reason.lower().startswith(("location:", "backtrace"))]
    return f"{first} {': '.join(reasons)}" if reasons else first
