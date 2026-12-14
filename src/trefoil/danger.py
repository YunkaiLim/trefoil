"""Memory danger alerts: who is using the memory when it runs short.

``[report] danger_ram_free_mb``, ``danger_commit_percent`` and ``danger_vram_free_mb`` set
danger lines. When a tick's reading crosses one, an alert is written (a file next to the
reports, and the report hook) listing the processes with the largest working sets and, where
it can tell, the queue task that owns each: the process tree under a running task's own
process (found by its command line or task folder), or under the pid in a lock file. The
alert says what Trefoil is doing and what the owner could do.

Trefoil never kills, pauses or signals anything here (D35): it reads the process table,
nothing more. Alerts are de-duplicated: one per ``danger_cooldown_minutes`` while the
danger lasts, and a new crossing inside that time does not alert again.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from trefoil.timeutil import from_iso, to_iso

STATE_FILE = "danger_state.json"
DEFAULT_COOLDOWN_MINUTES = 30.0
MAX_COOLDOWN_MINUTES = 10080  # one week; larger values only overflow the clock arithmetic
DEFAULT_TOP = 5
_MB = 1024 * 1024


@dataclass(frozen=True)
class DangerSettings:
    """The danger keys of ``[report]``; 0 switches a line off."""

    ram_free_mb: float = 0.0
    commit_percent: float = 0.0
    vram_free_mb: float = 0.0
    cooldown_minutes: float = DEFAULT_COOLDOWN_MINUTES
    top: int = DEFAULT_TOP

    @property
    def enabled(self) -> bool:
        return bool(self.ram_free_mb or self.commit_percent or self.vram_free_mb)


KEYS = ("danger_ram_free_mb", "danger_commit_percent", "danger_vram_free_mb", "danger_cooldown_minutes", "danger_top")


def settings_from_table(table: Mapping[str, Any], problems: list[str]) -> DangerSettings:
    values: dict[str, Any] = {}
    for key, name in (("danger_ram_free_mb", "ram_free_mb"), ("danger_vram_free_mb", "vram_free_mb"),
                      ("danger_cooldown_minutes", "cooldown_minutes")):
        if key in table:
            value = table[key]
            if not _number(value) or value < 0:
                problems.append(f"[report] {key} must be a number of 0 or more")
            elif name == "cooldown_minutes" and value > MAX_COOLDOWN_MINUTES:
                problems.append(f"[report] {key} must be at most {MAX_COOLDOWN_MINUTES}")
            else:
                values[name] = float(value)
    if "danger_commit_percent" in table:
        value = table["danger_commit_percent"]
        if not _number(value) or not 0 <= value <= 100:
            problems.append("[report] danger_commit_percent must be a percentage from 0 to 100")
        else:
            values["commit_percent"] = float(value)
    if "danger_top" in table:
        value = table["danger_top"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            problems.append("[report] danger_top must be a whole number of 1 or more")
        else:
            values["top"] = value
    return DangerSettings(**values)


# -- what the machine shows ------------------------------------------------------------


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    ppid: int | None
    name: str
    working_set_mb: float
    cmdline: tuple[str, ...] = ()


@dataclass(frozen=True)
class Memory:
    ram_free_mb: float | None
    commit_percent: float | None = None
    vram_free_mb: float | None = None  # the GPU with the least free VRAM


def read_processes(process_iter: Callable[..., Iterable[Any]] | None = None) -> list[ProcessInfo]:
    """The process table with each process's working set (psutil's ``rss``, which is the
    working set on Windows). Processes that vanish or deny access are left out; this only reads."""
    if process_iter is None:
        import psutil

        process_iter = psutil.process_iter
    found = []
    for process in process_iter(["pid", "ppid", "name", "memory_info", "cmdline"]):
        try:
            info = process.info
        except Exception:  # noqa: BLE001 - a process that went away
            continue
        memory = info.get("memory_info")
        rss = getattr(memory, "rss", None)
        pid = info.get("pid")
        if not isinstance(pid, int) or not isinstance(rss, (int, float)):
            continue
        cmdline = info.get("cmdline") or ()
        found.append(ProcessInfo(pid, info.get("ppid") if isinstance(info.get("ppid"), int) else None,
                                 str(info.get("name") or "?"), rss / _MB,
                                 tuple(str(part) for part in cmdline) if isinstance(cmdline, (list, tuple)) else ()))
    return found


def commit_percent(meminfo: Path = Path("/proc/meminfo"), psutil_module: Any = None) -> float | None:
    """System commit charge as a percent of the commit limit. Linux: ``Committed_AS`` of
    ``CommitLimit`` in /proc/meminfo. Elsewhere: RAM in use plus page file in use, of RAM
    plus page file (psutil), which is close to Windows' commit charge. None when unknown."""
    try:
        text = meminfo.read_text(encoding="ascii", errors="replace")
    except OSError:
        text = ""
    values = {}
    for line in text.splitlines():
        match = re.match(r"(\w+):\s+(\d+)", line)
        if match:
            values[match.group(1)] = int(match.group(2))
    if values.get("CommitLimit"):
        return 100.0 * values.get("Committed_AS", 0) / values["CommitLimit"]
    try:
        psutil = psutil_module
        if psutil is None:
            import psutil
        memory, swap = psutil.virtual_memory(), psutil.swap_memory()
        limit = memory.total + swap.total
        return 100.0 * (memory.total - memory.available + swap.used) / limit if limit else None
    except Exception:  # noqa: BLE001 - unknown is an answer
        return None


def memory_from(reading: Any, commit: float | None) -> Memory:
    """``Memory`` from a ``HardwareReading`` (or None) and a commit percent."""
    if reading is None:
        return Memory(None, commit, None)
    free_vram = [gpu.vram_total_mb - gpu.vram_used_mb for gpu in reading.gpus if gpu.vram_total_mb > 0]
    return Memory(reading.ram_free_mb, commit, min(free_vram) if free_vram else None)


def crossed(settings: DangerSettings, memory: Memory) -> list[str]:
    lines = []
    if settings.ram_free_mb and memory.ram_free_mb is not None and memory.ram_free_mb < settings.ram_free_mb:
        lines.append(f"free RAM {memory.ram_free_mb:.0f} MB is below the danger line of {settings.ram_free_mb:g} MB")
    if settings.commit_percent and memory.commit_percent is not None and memory.commit_percent >= settings.commit_percent:
        lines.append(f"commit charge {memory.commit_percent:.0f}% is at or above the danger line of "
                     f"{settings.commit_percent:g}%")
    if settings.vram_free_mb and memory.vram_free_mb is not None and memory.vram_free_mb < settings.vram_free_mb:
        lines.append(f"free VRAM {memory.vram_free_mb:.0f} MB is below the danger line of {settings.vram_free_mb:g} MB")
    return lines


# -- who owns a process ---------------------------------------------------------------


@dataclass(frozen=True)
class TaskRef:
    """What the owner mapping needs of a running queue task."""

    id: int
    command: str
    folder: str = ""  # the task folder as written in its command, if any
    label: str = ""


@dataclass(frozen=True)
class LockRef:
    name: str
    pid: int | None
    owner: str = ""  # the lock file's owner line


def normalize(text: str) -> str:
    """Command lines compared across Windows and Linux: ``\\`` becomes ``/``, quotes go,
    ``.exe`` is dropped from words, case and repeated spaces are ignored."""
    text = text.replace("\\", "/").replace('"', " ").replace("'", " ").lower()
    words = [re.sub(r"\.exe$", "", word) for word in text.split()]
    return " ".join(words)


def owners(processes: Sequence[ProcessInfo], tasks: Sequence[TaskRef], locks: Sequence[LockRef]) -> dict[int, str]:
    """pid -> who owns it: ``task #N`` (its command line or task folder is in the process's
    command line, or a lock naming the task points at it) or ``lock NAME`` (a lock held by
    a process no task matches), for that process and every process under it."""
    children: dict[int, list[int]] = {}
    for process in processes:
        if process.ppid is not None and process.ppid != process.pid:
            children.setdefault(process.ppid, []).append(process.pid)
    roots: dict[int, str] = {}
    for process in processes:
        line = normalize(" ".join(process.cmdline))
        if not line:
            continue
        for task in tasks:
            command, folder = normalize(task.command), normalize(task.folder)
            if (command and command in line) or (folder and re.search(rf"(^|[ /=]){re.escape(folder)}($|[ /])", line)):
                roots.setdefault(process.pid, f"task #{task.id}")
                break
    for lock in locks:
        if lock.pid is None or lock.pid in roots:
            continue
        owner = normalize(lock.owner)
        task = next((task for task in tasks if owner and (
            (task.label and normalize(task.label) in owner) or (task.folder and normalize(task.folder) in owner)
            or f"#{task.id}" in owner.split())), None)
        roots[lock.pid] = f"task #{task.id} (via lock {lock.name})" if task else f"lock {lock.name}"
    owned: dict[int, str] = {}
    for root in sorted(roots):  # the outermost root wins for a nested process
        stack = [root]
        seen: set[int] = set()
        while stack:
            pid = stack.pop()
            if pid in seen or pid in owned:
                continue
            seen.add(pid)
            owned[pid] = roots[root]
            stack.extend(children.get(pid, ()))
    return owned


# -- the alert ------------------------------------------------------------------------


@dataclass(frozen=True)
class Alert:
    at: datetime
    crossed: tuple[str, ...]
    top: tuple[tuple[ProcessInfo, str], ...]  # (process, owner or "")
    held_for_hardware: int
    markdown: str
    data: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(dict(self.data)))


def build_alert(now: datetime, lines: Sequence[str], processes: Sequence[ProcessInfo], owned: Mapping[int, str],
                held_for_hardware: int, top: int = DEFAULT_TOP) -> Alert:
    largest = sorted(processes, key=lambda process: (-process.working_set_mb, process.pid))[:top]
    rows = tuple((process, owned.get(process.pid, "")) for process in largest)
    md = [f"# Trefoil memory alert {to_iso(now)[:19]}", "", "Danger line crossed:"]
    md += [f"- {line}" for line in lines]
    md += ["", f"## Largest processes by working set (top {len(rows)})", "",
           "| pid | process | working set | owner |", "| --- | --- | --- | --- |"]
    md += [f"| {process.pid} | {process.name} | {process.working_set_mb:,.0f} MB | {owner or 'unknown'} |"
           for process, owner in rows]
    doing = ("Trefoil is holding new releases while the hardware limits are crossed "
             f"({held_for_hardware} task(s) held for a hardware limit on the last tick). "
             if held_for_hardware else
             "Trefoil holds new releases whenever a hardware limit in [hardware.thresholds] is crossed; "
             "no task was held for one on the last tick, so the danger line is below those limits. ")
    md += ["", "## What Trefoil is doing", "",
           doing + "It does not stop, pause or signal any process, these included.",
           "", "## What you could do", ""]
    tasks_named = list(dict.fromkeys(owner for _, owner in rows if owner.startswith("task #")))
    if tasks_named:
        md.append(f"- Check {', '.join(tasks_named)}: if one is stuck or leaking, stop it yourself "
                  "(for example `pueue kill <id>`) or let it finish.")
    if any(not owner for _, owner in rows):
        md.append("- A large process with an unknown owner is outside the queue; close it if you do not need it.")
    md.append("- Lower `max_parallel`, or add `[lanes.X.scale]` bands, for the lanes whose tasks use the most memory.")
    data = {
        "at": to_iso(now), "crossed": list(lines), "held_for_hardware": held_for_hardware,
        "top": [{"pid": process.pid, "name": process.name, "working_set_mb": round(process.working_set_mb),
                 "owner": owner or None} for process, owner in rows],
    }
    return Alert(now, tuple(lines), rows, held_for_hardware, "\n".join(md) + "\n", data)


class DangerWatch:
    """Fires an alert when a danger line is crossed, at most once per cool-down.

    The time of the last alert is kept in ``state_path`` (when given), so a restarted
    governor does not alert again inside the cool-down."""

    def __init__(self, settings: DangerSettings, state_path: Path | None = None):
        self.settings = settings
        self.state_path = state_path
        self._last: datetime | None = None
        self._loaded = state_path is None

    def due(self, lines: Sequence[str], now: datetime) -> bool:
        if not lines or not self.settings.enabled:
            return False
        last = self._load()
        # A last alert in the future (a clock that stepped back, or a state file written by a
        # clock that was ahead) is stale: it must not silence alerts until the clock catches up.
        return last is None or last > now or now - last >= timedelta(minutes=self.settings.cooldown_minutes)

    def check(self, memory: Memory, now: datetime, processes: Callable[[], Sequence[ProcessInfo]],
              tasks: Sequence[TaskRef], locks: Sequence[LockRef], held_for_hardware: int = 0) -> Alert | None:
        """The alert to deliver now, or None. ``processes`` is read only when an alert is due."""
        lines = crossed(self.settings, memory)
        if not self.due(lines, now):
            return None
        table = list(processes())
        alert = build_alert(now, lines, table, owners(table, tasks, locks), held_for_hardware, self.settings.top)
        self._last = now
        self._save()
        return alert

    def _load(self) -> datetime | None:
        if not self._loaded:
            self._loaded = True
            try:
                self._last = from_iso(json.loads(self.state_path.read_text(encoding="utf-8"))["last_alert"])
            except (OSError, ValueError, KeyError, TypeError):
                self._last = None
        return self._last

    def _save(self) -> None:
        if self.state_path is None or self._last is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({"last_alert": to_iso(self._last)}) + "\n", encoding="utf-8")
        except OSError:
            pass  # the cool-down then holds for this process only


def alert_path(directory: Path, now: datetime) -> Path:
    return Path(directory) / f"alert-{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}.md"


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
