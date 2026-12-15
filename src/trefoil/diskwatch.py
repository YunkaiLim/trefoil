"""Who is using the disk: the size of each running task's folder over time, and free
space per drive (GOVERNOR.md 8.14).

Everything here only reads. A folder is measured with a bounded walk (at most
``entries`` directory entries, links not followed); a walk that hit the bound is marked
partial and never used for a growth rate, because a partial size can shrink or grow for
no reason. Sizes are kept as rows in the decision log (``event: disk``), so a restart and
a one-off ``trefoil report`` see the same history.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trefoil.timeutil import from_iso

EVENT = "disk"
DEFAULT_ENTRIES = 20000
MIN_SPAN_MINUTES = 1.0  # two sizes closer together than this say nothing about a rate
TOP = 3
MB = 1024 * 1024

Scan = Callable[[str], Iterable[Any]]
Usage = Callable[[Path], Any]
Device = Callable[[Path], Any]


@dataclass(frozen=True)
class DiskSettings:
    """``[governor]`` keys ``disk_sample_minutes``, ``disk_warn_gb_per_hour`` and ``disk_scan_entries``."""

    sample_minutes: float = 0.0  # 0 = folders are not measured
    warn_gb_per_hour: float = 0.0  # 0 = no warning
    entries: int = DEFAULT_ENTRIES  # directory entries read per folder per sample, at most

    @property
    def enabled(self) -> bool:
        return self.sample_minutes > 0


def window_minutes(sample_minutes: float) -> float:
    """How far back growth is measured: an hour, or four samples when those take longer."""
    return max(60.0, 4 * sample_minutes)


def shown(path: Path, root: Path) -> str:
    """``path`` relative to the project root when it is inside it, with forward slashes."""
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return Path(path).as_posix()


def measure(folder: Path, entries: int = DEFAULT_ENTRIES, scan: Scan = os.scandir) -> tuple[float, bool]:
    """``(size in MB, complete)`` of the files under ``folder``. Reads at most ``entries``
    directory entries and follows no links. What cannot be read is skipped; ``complete`` is
    False when the bound was hit or the folder itself could not be read."""
    total = 0
    seen = 0
    complete = True
    pending = [str(folder)]
    first = True
    while pending:
        current = pending.pop()
        try:
            listing = scan(current)
        except OSError:
            if first:
                return 0.0, False
            continue
        first = False
        try:
            for entry in listing:
                seen += 1
                if seen > entries:
                    complete = False
                    pending.clear()
                    break
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    else:
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
        finally:
            close = getattr(listing, "close", None)
            if callable(close):
                close()
    return total / MB, complete


@dataclass(frozen=True)
class Sample:
    task: int
    start: str  # the task's start time (ISO): a restarted task with the same id is a new run
    folder: str
    mb: float
    complete: bool = True
    label: str = ""
    lane: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"task": self.task, "start": self.start, "folder": self.folder, "mb": round(self.mb, 1)}
        if not self.complete:
            data["partial"] = True
        if self.label:
            data["label"] = self.label
        if self.lane:
            data["lane"] = self.lane
        return data


@dataclass(frozen=True)
class Growth:
    """One running task's folder between its first and its latest complete size in the window."""

    task: int
    folder: str
    mb: float  # the latest size
    grown_mb: float
    minutes: float
    label: str = ""
    lane: str = ""

    @property
    def gb_per_hour(self) -> float:
        return (self.grown_mb / 1024) / (self.minutes / 60) if self.minutes > 0 else 0.0

    @property
    def key(self) -> tuple[int, str]:
        return self.task, self.folder

    def describe(self) -> str:
        label = f" ({self.label})" if self.label else ""
        return (f"task {self.task}{label} grew {_gb(self.grown_mb)} in {self.minutes:.0f} min "
                f"({self.gb_per_hour:.1f} GB/h), now {_gb(self.mb)} in {self.folder}")

    def to_dict(self) -> dict[str, Any]:
        return {"task": self.task, "label": self.label, "lane": self.lane, "folder": self.folder,
                "mb": round(self.mb, 1), "grown_mb": round(self.grown_mb, 1), "minutes": round(self.minutes, 1),
                "gb_per_hour": round(self.gb_per_hour, 2)}


def samples_from_rows(rows: Iterable[Mapping[str, Any]]) -> list[tuple[datetime, Sample]]:
    """The sizes in ``event: disk`` rows, oldest first. Rows that cannot be read are skipped."""
    found: list[tuple[datetime, Sample]] = []
    for row in rows:
        if row.get("event") != EVENT or not isinstance(row.get("tasks"), list):
            continue
        try:
            at = from_iso(str(row.get("at")))
        except ValueError:
            continue
        for item in row["tasks"]:
            if not isinstance(item, Mapping):
                continue
            task, size = item.get("task"), item.get("mb")
            if not isinstance(task, int) or isinstance(task, bool) or not isinstance(size, (int, float)) or isinstance(size, bool):
                continue
            found.append((at, Sample(task=task, start=str(item.get("start") or ""), folder=str(item.get("folder") or ""),
                                     mb=float(size), complete=item.get("partial") is not True,
                                     label=str(item.get("label") or ""), lane=str(item.get("lane") or ""))))
    found.sort(key=lambda pair: pair[0])
    return found


def growth(history: Iterable[tuple[datetime, Sample]], running: Mapping[int, str], now: datetime,
           window_minutes: float) -> list[Growth]:
    """Growth of every task in ``running`` (task id -> its start time, ISO) over the last
    ``window_minutes``, fastest first. Only complete sizes of the current run count, and a
    task needs two of them at least ``MIN_SPAN_MINUTES`` apart. A folder that shrank or
    stayed the same is left out."""
    since = now - timedelta(minutes=window_minutes)
    runs: dict[tuple[int, str], list[tuple[datetime, Sample]]] = {}
    for at, sample in history:
        if at < since or at > now or not sample.complete or running.get(sample.task) != sample.start:
            continue
        runs.setdefault((sample.task, sample.folder), []).append((at, sample))
    found = []
    for (task, folder), items in runs.items():
        (first_at, first), (last_at, last) = items[0], items[-1]
        minutes = (last_at - first_at).total_seconds() / 60
        grown = last.mb - first.mb
        if minutes < MIN_SPAN_MINUTES or grown <= 0:
            continue
        found.append(Growth(task=task, folder=folder, mb=last.mb, grown_mb=grown, minutes=minutes, label=last.label,
                            lane=last.lane))
    found.sort(key=lambda item: (-item.gb_per_hour, item.task))
    return found


def top_reason(growers: Sequence[Growth], limit: int = TOP) -> str:
    """One hold reason naming the fastest growing task folders; empty when there are none."""
    if not growers:
        return ""
    return "largest disk growth among running tasks: " + "; ".join(item.describe() for item in growers[:limit])


@dataclass(frozen=True)
class Drive:
    path: str  # one path on the drive, as given
    free_mb: float | None
    total_mb: float | None
    lanes: tuple[str, ...] = ()
    note: str = ""  # why it could not be read

    def describe(self) -> str:
        lanes = f" (lanes {', '.join(self.lanes)})" if self.lanes else ""
        if self.free_mb is None:
            return f"{self.path}{lanes}: free space not read ({self.note})"
        total = f" of {_gb(self.total_mb)}" if self.total_mb else ""
        return f"{self.path}{lanes}: {_gb(self.free_mb)} free{total}"

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "lanes": list(self.lanes), "note": self.note,
                "free_mb": None if self.free_mb is None else round(self.free_mb, 1),
                "total_mb": None if self.total_mb is None else round(self.total_mb, 1)}


def _device(path: Path) -> Any:
    return os.stat(path).st_dev


def drives(paths: Iterable[tuple[str, str]], usage: Usage = shutil.disk_usage, device: Device = _device) -> list[Drive]:
    """Free space once per drive. ``paths`` holds ``(path, lane)`` pairs (lane may be empty);
    paths on the same drive are merged, the first one names it and the lanes are collected.
    A path that does not exist yet is read at its nearest existing parent."""
    merged: dict[Any, dict[str, Any]] = {}
    for raw, lane in paths:
        if not raw:
            continue
        path = Path(raw)
        key: Any
        note = ""
        probe = path
        try:
            while True:
                try:
                    key = device(probe)
                    break
                except FileNotFoundError:
                    if probe.parent == probe:
                        raise
                    probe = probe.parent
        except OSError as exc:
            key, note = ("unread", str(path)), exc.strerror or str(exc)
        entry = merged.setdefault(key, {"path": probe, "lanes": [], "note": note})
        if lane and lane not in entry["lanes"]:
            entry["lanes"].append(lane)
    found = []
    for entry in merged.values():
        shown = Path(entry["path"]).as_posix()
        lanes = tuple(sorted(entry["lanes"]))
        if entry["note"]:
            found.append(Drive(shown, None, None, lanes, entry["note"]))
            continue
        try:
            reading = usage(entry["path"])
            found.append(Drive(shown, reading.free / MB, reading.total / MB, lanes))
        except OSError as exc:
            found.append(Drive(shown, None, None, lanes, exc.strerror or str(exc)))
    found.sort(key=lambda drive: drive.path)
    return found


def render(drive_list: Sequence[Drive], growers: Sequence[Growth], warn_gb_per_hour: float = 0.0, limit: int = 10) -> list[str]:
    """The owner report's "Disk" section; empty when there is nothing to show."""
    if not drive_list and not growers:
        return []
    lines = ["## Disk", ""]
    lines += [f"- {drive.describe()}" for drive in drive_list]
    if growers:
        lines += ["", "Fastest growing task folders:", ""]
        for item in growers[:limit]:
            over = warn_gb_per_hour > 0 and item.gb_per_hour >= warn_gb_per_hour
            lines.append(f"- {item.describe()}" + (f" (over the {warn_gb_per_hour:g} GB/h warning)" if over else ""))
    return lines


def _gb(megabytes: float | None) -> str:
    return f"{(megabytes or 0.0) / 1024:.1f} GB"
