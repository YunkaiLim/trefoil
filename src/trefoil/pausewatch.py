"""Pauses of governed tasks, as the governor sees them from one tick to the next (issue 46).

``PauseWatch.observe`` turns the queue's paused tasks into one ``paused`` row when a pause
is first seen and one ``resumed`` row, with how long it lasted, when the task is seen
running again. A pause belongs to one run: it is keyed by the task id and the run's start,
so an id the queue reuses is new work. The open pauses are read back from the decision log
once per mode, so a restarted governor neither reports a pause twice nor loses its start.

The times are the governor's own sightings, so they are exact to one tick: a pause began
at most one tick before ``paused_at``, and ended at most one tick before ``resumed_at``.

``stale_files`` lists the answer files a run wrote while it was paused: what they say may
no longer hold (a lock it named may be free by the time someone reads them).

Everything here only reads. The governor never pauses, resumes or stops a task for this.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from trefoil.executors.pueue import DONE, PAUSED, RUNNING, ExternalTask
from trefoil.timeutil import from_iso, to_iso

PAUSED_EVENT = "paused"
RESUMED_EVENT = "resumed"
EVENTS = (PAUSED_EVENT, RESUMED_EVENT)


def span(seconds: float) -> str:
    """``2h 0m``, ``45m``, ``30s``."""
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds}s"
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


@dataclass(frozen=True)
class Pause:
    """One pause of one run of a governed task."""

    task: int
    lane: str
    start: str  # the run's start (ISO), "" when the queue showed none
    paused_at: datetime  # the first tick that saw it paused
    resumed_at: datetime | None = None  # the first tick that saw it running again (for a finished one, its end)
    label: str = ""
    seen: str = ""  # how it was seen again: "Running", "Done (Success)"

    @property
    def key(self) -> tuple[int, str]:
        return self.task, self.start

    @property
    def event(self) -> str:
        return PAUSED_EVENT if self.resumed_at is None else RESUMED_EVENT

    def seconds(self, now: datetime | None = None) -> float | None:
        """How long it was paused; an open pause counts up to ``now`` (``None`` without it)."""
        until = self.resumed_at or now
        return None if until is None else max(0.0, (until - self.paused_at).total_seconds())

    def describe(self, now: datetime | None = None) -> str:
        if self.resumed_at is None:
            so_far = self.seconds(now)
            return f"paused since {_short(self.paused_at)}" + (f" ({span(so_far)} so far)" if so_far is not None else "")
        if not self.seen or self.seen == RUNNING:
            after = f"running again {_short(self.resumed_at)}"
        else:  # it finished before a tick saw it run again
            after = f"ended {_short(self.resumed_at)}, {self.seen}" + ("" if "Killed" in self.seen else ", resumed before that")
        return f"paused {span(self.seconds() or 0)} (seen paused {_short(self.paused_at)}, {after})"

    def to_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {"task": self.task, "lane": self.lane, "label": self.label, "start": self.start,
                               "paused_at": to_iso(self.paused_at)}
        if self.resumed_at is not None:
            row.update(resumed_at=to_iso(self.resumed_at), paused_s=round(self.seconds() or 0),
                       paused_for=span(self.seconds() or 0), seen=self.seen)
        row["notes"] = [self.describe()]
        return row

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Pause | None:
        """A ``paused`` or ``resumed`` decision-log row, else ``None``."""
        if row.get("event") not in EVENTS:
            return None
        task = row.get("task")
        if not isinstance(task, int) or isinstance(task, bool):
            return None
        try:
            paused_at = from_iso(str(row.get("paused_at") or ""))
            resumed_at = from_iso(str(row["resumed_at"])) if row.get("event") == RESUMED_EVENT else None
        except (KeyError, ValueError):
            return None
        return cls(task, str(row.get("lane") or ""), str(row.get("start") or ""), paused_at, resumed_at,
                   str(row.get("label") or ""), str(row.get("seen") or ""))


def open_pauses(rows: Iterable[Mapping[str, Any]], mode: str | None = None) -> dict[tuple[int, str], Pause]:
    """The pauses ``rows`` opened and did not close, by run (of ``mode`` only, when given)."""
    found: dict[tuple[int, str], Pause] = {}
    for row in rows:
        if mode is not None and row.get("mode") != mode:
            continue
        pause = Pause.from_row(row)
        if pause is None:
            continue
        if pause.resumed_at is None:
            found.setdefault(pause.key, pause)
        else:
            found.pop(pause.key, None)
    return found


def episodes(rows: Iterable[Mapping[str, Any]]) -> list[Pause]:
    """Every pause on record, open ones included, one per run and time: the rows of both modes
    are merged, so a pause that shadow and run mode both saw is listed once."""
    by_run: dict[tuple[int, str], list[Pause]] = {}
    for row in rows:
        pause = Pause.from_row(row)
        if pause is not None:
            by_run.setdefault(pause.key, []).append(pause)
    merged: list[Pause] = []
    far = datetime.max.replace(tzinfo=timezone.utc)
    for items in by_run.values():
        items.sort(key=lambda item: item.paused_at)
        run: list[Pause] = []
        for item in items:
            if run and item.paused_at <= (run[-1].resumed_at or far):  # the same pause, seen again
                last = run[-1]
                ends = [pause for pause in (last, item) if pause.resumed_at is not None]
                if ends:  # the first sighting of it running again is the closest to the real resume
                    first = min(ends, key=lambda pause: pause.resumed_at or far)
                    run[-1] = replace(last, resumed_at=first.resumed_at, seen=first.seen)
                continue
            run.append(item)
        merged.extend(run)
    merged.sort(key=lambda item: (item.paused_at, item.task))
    return merged


class PauseWatch:
    """Pause and resume sightings of governed tasks, once each (see the module docstring)."""

    def __init__(self, history: Callable[[], Iterable[Mapping[str, Any]]] = lambda: ()):
        self._history = history  # the decision-log rows, read once per mode
        self._open: dict[str, dict[tuple[int, str], Pause]] = {}

    def observe(self, tasks: Sequence[ExternalTask], groups: Mapping[str, str], now: datetime,
                mode: str) -> tuple[Pause, ...]:
        """The pauses first seen at this tick, and the pauses that ended (with their length)."""
        if mode not in self._open:
            self._open[mode] = open_pauses(self._history(), mode)
        current = self._open[mode]
        events: list[Pause] = []
        present: set[tuple[int, str]] = set()
        for task in tasks:
            lane = groups.get(task.group)
            if not lane:
                continue
            key = (task.id, to_iso(task.start) if task.start else "")
            present.add(key)
            if task.status == PAUSED:
                if key not in current:
                    current[key] = Pause(task.id, lane, key[1], now, label=task.label or "")
                    events.append(current[key])
            elif key in current:
                pause = current.pop(key)
                if task.status == RUNNING:
                    events.append(replace(pause, resumed_at=now, seen=RUNNING))
                elif task.status == DONE and task.result != "Killed":  # resumed and finished between two ticks
                    until = min(now, task.end) if task.end is not None else now
                    events.append(replace(pause, resumed_at=max(until, pause.paused_at), seen=task.describe()))
        for key in [key for key in current if key not in present]:
            del current[key]  # left the queue: nothing more can be seen of it
        return tuple(events)


@dataclass(frozen=True)
class StaleFile:
    """An answer file a run wrote while it was paused."""

    name: str
    written_at: datetime
    pause: Pause

    def describe(self) -> str:
        return f"{self.name} written {_short(self.written_at)} while the task was paused, may be stale"

    def to_dict(self) -> dict[str, Any]:
        return {"file": self.name, "written_at": to_iso(self.written_at), "paused_at": to_iso(self.pause.paused_at),
                "resumed_at": to_iso(self.pause.resumed_at) if self.pause.resumed_at else None,
                "message": self.describe()}


def stale_files(pauses: Sequence[Pause], folder: Path | None, names: Iterable[str], *,
                end: datetime | None = None, now: datetime | None = None) -> list[StaleFile]:
    """The files of ``names`` in ``folder`` last written inside one of ``pauses`` (one run's):
    from the tick that saw it paused to the tick that saw it running again; an open pause runs
    to the run's ``end``, else to ``now``. Reads file times only."""
    if folder is None or not pauses:
        return []
    found: list[StaleFile] = []
    for name in dict.fromkeys(names):
        try:
            written = datetime.fromtimestamp((Path(folder) / name).stat().st_mtime, timezone.utc)
        except (OSError, ValueError):
            continue
        for pause in pauses:
            until = pause.resumed_at or end or now
            if pause.paused_at <= written and (until is None or written <= until):
                found.append(StaleFile(name, written, pause))
                break
    return found


def _short(moment: datetime) -> str:
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%d %H:%M UTC")


__all__ = ["EVENTS", "PAUSED_EVENT", "RESUMED_EVENT", "Pause", "PauseWatch", "StaleFile", "episodes", "open_pauses",
           "span", "stale_files"]
