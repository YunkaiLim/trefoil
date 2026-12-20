"""Read lock files that other processes own. Trefoil never creates, edits or removes one.

Three common formats are understood (GOVERNOR.md section 3):

``pid|owner|iso``
    one line ``<pid>|<owner>|<timestamp>``; a timestamp without an offset is local time.
``owner HH:MM``
    one line ``<owner> <HH:MM>``, local time of day, no pid.
``dir-owner-file``
    a directory created atomically, holding an ``owner`` file whose first line names the holder.

A lock that exists is held. Whether it looks stale (its pid is gone, or it is older
than ``stale_after_minutes``) is only reported as a hint for the owner: a stale-looking
lock still holds tasks that need it, because the process that owns it decides.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

import psutil

from trefoil.config import Config, ConfigError, load_extension_table

PID_OWNER_ISO = "pid|owner|iso"
OWNER_CLOCK = "owner HH:MM"
DIR_OWNER_FILE = "dir-owner-file"
LOCK_FORMATS = (PID_OWNER_ISO, OWNER_CLOCK, DIR_OWNER_FILE)

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_CLOCK_LINE = re.compile(r"(?:(.*?)\s+)?(\d{1,2}):(\d{2})")
_EXTRA_DIGITS = re.compile(r"(\.\d{6})\d+")
_READ_LIMIT = 4096  # a lock line is short; never read more than this
_MAX_PID = 2**32 - 1  # a larger number in the pid field is not a pid (epoch milliseconds, interleaved writes)

PidAlive = Callable[[int], bool]


@dataclass(frozen=True)
class LockSpec:
    """Where one lock lives and how to read it. ``name`` matches ``lock:<name>`` resources."""

    name: str
    path: Path
    format: str
    stale_after_minutes: float = 0.0  # 0: no age rule; past it the lock is only reported as stale-looking
    owner_file: str = "owner"  # the file inside a dir-owner-file lock

    def __post_init__(self) -> None:
        problems = _spec_problems(self.name, self.format, self.stale_after_minutes, self.owner_file)
        if problems:
            raise ValueError("; ".join(problems))
        object.__setattr__(self, "path", Path(self.path))


@dataclass(frozen=True)
class LockState:
    held: bool
    owner: str = ""
    pid: int | None = None
    since: datetime | None = None  # UTC
    stale_hint: str = ""  # why the lock looks stale or unreadable; empty when it looks live

    def describe(self, name: str) -> str:
        if not self.held:
            return f"lock {name} is free"
        text = f"lock {name} is held"
        if self.owner:
            text += f" by {self.owner!r}"
        if self.since is not None:
            text += f" since {self.since:%Y-%m-%d %H:%M} UTC"
        if self.stale_hint:
            text += f" ({self.stale_hint})"
        return text


def default_pid_alive(pid: int) -> bool:
    """True while a process with this pid exists. Only reads the process table. A pid the
    process table cannot look up (out of range on this platform, for example) counts as
    not running; the lock still holds, only its stale hint says so."""
    try:
        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001 - OverflowError on Windows for pids of 2**31 and above, among others
        return False


def read_locks(
    specs: Iterable[LockSpec],
    now: datetime,
    pid_alive: PidAlive | None = None,
    local_tz: tzinfo | None = None,
) -> dict[str, LockState]:
    """``{name: LockState}`` for every spec. Read-only: nothing is created or removed.
    A lock that cannot be read for any reason is held (fail closed), with the reason as
    its stale hint: one malformed lock file must not stop the caller."""
    states: dict[str, LockState] = {}
    for spec in specs:
        try:
            states[spec.name] = read_lock(spec, now, pid_alive, local_tz)
        except Exception as exc:  # noqa: BLE001 - a lock file written by anyone, in any shape
            states[spec.name] = LockState(held=True, stale_hint=f"cannot be read: {type(exc).__name__}: {exc}")
    return states


def read_lock(spec: LockSpec, now: datetime, pid_alive: PidAlive | None = None, local_tz: tzinfo | None = None) -> LockState:
    pid_alive = pid_alive or default_pid_alive
    path = spec.path
    try:
        if not path.exists():
            return LockState(held=False)
        is_dir = path.is_dir()
    except OSError as exc:
        return LockState(held=True, stale_hint=f"cannot be checked: {exc.strerror or exc}")
    if spec.format == DIR_OWNER_FILE:
        if not is_dir:
            owner, problem = _read_line(path)
            return _aged(spec, LockState(True, owner, None, _mtime(path), problem or "expected a directory, found a file"), now)
        owner_path = path / spec.owner_file
        has_owner = _is_file(owner_path)
        owner, problem = _read_line(owner_path) if has_owner else ("", "")
        since = _mtime(owner_path) if has_owner else _mtime(path)
        return _aged(spec, LockState(True, owner, None, since, problem), now)
    if is_dir:
        return LockState(held=True, since=_mtime(path), stale_hint="expected a file, found a directory")
    line, problem = _read_line(path)
    if problem:
        return LockState(held=True, since=_mtime(path), stale_hint=problem)
    if spec.format == PID_OWNER_ISO:
        state = parse_pid_owner_iso(line, local_tz)
        if state.pid is not None and not state.stale_hint and not pid_alive(state.pid):
            state = LockState(True, state.owner, state.pid, state.since, f"looks stale: pid {state.pid} is not running")
    else:
        state = parse_owner_clock(line, now, local_tz)
    if state.since is None:
        state = LockState(True, state.owner, state.pid, _mtime(path), state.stale_hint)
    return _aged(spec, state, now)


def parse_pid_owner_iso(line: str, local_tz: tzinfo | None = None) -> LockState:
    """``<pid>|<owner>|<timestamp>``. The owner may itself contain ``|``."""
    text = line.strip()
    head, sep, rest = text.partition("|")
    owner, sep2, stamp = rest.rpartition("|") if sep else ("", "", "")
    if not sep or not sep2:
        return LockState(True, owner=text, stale_hint="not in the pid|owner|time format")
    digits = head.strip()
    pid = int(digits) if digits.isascii() and digits.isdigit() and int(digits) <= _MAX_PID else None
    since = _timestamp(stamp.strip(), local_tz)
    hint = ""
    if pid is None:
        hint = "no readable pid"
    elif since is None and stamp.strip():
        hint = "no readable time"
    return LockState(True, owner=owner.strip(), pid=pid, since=since, stale_hint=hint)


def parse_owner_clock(line: str, now: datetime, local_tz: tzinfo | None = None) -> LockState:
    """``<owner> <HH:MM>``: the last time of day not after ``now``, in local time."""
    text = line.strip()
    match = _CLOCK_LINE.fullmatch(text)
    if not match or int(match.group(2)) > 23 or int(match.group(3)) > 59:
        return LockState(True, owner=text, stale_hint="no time of day in the lock line")
    zone = local_tz or now.astimezone().tzinfo
    local_now = now.astimezone(zone)
    since = local_now.replace(hour=int(match.group(2)), minute=int(match.group(3)), second=0, microsecond=0)
    if since > local_now:
        since -= timedelta(days=1)
    return LockState(True, owner=(match.group(1) or "").strip(), since=since.astimezone(timezone.utc))


def lock_specs_from_table(table: Mapping[str, Any], root: Path, where: str = "[resources.locks]") -> tuple[LockSpec, ...]:
    """Lock specs from a table such as::

        [resources.locks.engine]
        path = "locks/engine.lock"      # relative to the project root
        format = "pid|owner|iso"
        stale_after_minutes = 0

    Raises ``ConfigError`` listing every problem."""
    if not isinstance(table, Mapping):
        raise ConfigError([f"{where} must be a table"])
    problems: list[str] = []
    specs: list[LockSpec] = []
    for name, raw in table.items():
        here = f"{where[:-1]}.{name}]"
        if not isinstance(raw, Mapping):
            problems.append(f"{here} must be a table")
            continue
        before = len(problems)
        for key in raw:
            if key not in {"path", "format", "stale_after_minutes", "owner_file"}:
                problems.append(f"{here} unknown key {key!r}")
        path = raw.get("path")
        if not isinstance(path, str) or not path.strip():
            problems.append(f"{here} path is required")
        fmt = raw.get("format")
        stale = raw.get("stale_after_minutes", 0)
        owner_file = raw.get("owner_file", "owner")
        problems.extend(f"{here} {problem}" for problem in _spec_problems(str(name), fmt, stale, owner_file))
        if len(problems) == before:
            specs.append(LockSpec(str(name), Path(root) / path.strip(), fmt, float(stale), owner_file))
    if problems:
        raise ConfigError(problems)
    return tuple(specs)


def load_lock_specs(config: Config) -> tuple[LockSpec, ...]:
    """The lock specs in ``[resources.locks]`` of ``trefoil.toml``."""
    table = load_extension_table(config.root, "resources")
    return lock_specs_from_table(table.get("locks", {}) if isinstance(table, Mapping) else {}, config.root)


# -- helpers ---------------------------------------------------------------------


def _spec_problems(name: Any, fmt: Any, stale: Any, owner_file: Any) -> list[str]:
    problems = []
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        problems.append(f"lock name {name!r} must be letters, digits, '.', '_' or '-'")
    if fmt not in LOCK_FORMATS:
        problems.append(f"format must be one of: {', '.join(LOCK_FORMATS)} (got {fmt!r})")
    if not isinstance(stale, (int, float)) or isinstance(stale, bool) or not math.isfinite(stale) or stale < 0:
        problems.append("stale_after_minutes must be a number of 0 or more")
    if not isinstance(owner_file, str) or not owner_file.strip() or "/" in owner_file or "\\" in owner_file:
        problems.append("owner_file must be a plain file name")
    return problems


def _read_line(path: Path) -> tuple[str, str]:
    """The first non-empty line, and a problem when the file cannot be read."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(_READ_LIMIT)
    except OSError as exc:
        return "", f"cannot be read: {exc.strerror or exc}"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    for line in text.splitlines():
        if line.strip():
            return line.strip(), ""
    return "", ""


def _timestamp(text: str, local_tz: tzinfo | None) -> datetime | None:
    text = _EXTRA_DIGITS.sub(r"\1", text)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    try:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=local_tz) if local_tz is not None else moment.astimezone()
        return moment.astimezone(timezone.utc)
    except (OverflowError, OSError, ValueError):  # year 1 with an offset, or before 1970 on Windows
        return None


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def _aged(spec: LockSpec, state: LockState, now: datetime) -> LockState:
    if state.stale_hint or not spec.stale_after_minutes or state.since is None:
        return state
    age = (now - state.since).total_seconds() / 60.0
    if age <= spec.stale_after_minutes:
        return state
    hint = f"looks stale: older than {spec.stale_after_minutes:g} min"
    return LockState(state.held, state.owner, state.pid, state.since, hint)
