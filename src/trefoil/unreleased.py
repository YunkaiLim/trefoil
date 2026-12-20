"""Tasks that started without a governor release.

In run mode the governor is the only one that should start work in a governed group: a task
waits stashed until a tick releases it. A task added without ``--stashed`` is started by the
queue's own scheduler the moment a slot is free, past every check. This module finds those
starts after the fact, from the decision log and the queue's own start times, for the run
loop (one note per task), ``trefoil gov agreement`` and ``trefoil doctor``.

A start is judged only from the moment the decision log shows the governor in run mode: a
task that started before the first run-mode row was never the governor's to release. The
module only reads. It never touches the queue.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from trefoil.executors.pueue import ExternalTask
from trefoil.timeutil import from_iso, to_iso

RUN = "run"
RELEASE = "release"
EVENT = "unreleased"  # the decision-log row the run loop writes once per task
NEVER_SEEN = ("the governor never saw it waiting: it was added without --stashed and the queue started it in a free "
              "slot (add with `pueue add --stashed`)")
DELAYED = ("a delayed add: the queue enqueued it by itself when its delay ended and started it in a free slot "
           "(add with `pueue add --stashed` where a fresh check at the start is needed)")


@dataclass(frozen=True)
class Unreleased:
    """One task of a governed group that started although the governor did not release it."""

    task: int
    group: str
    lane: str
    start: datetime
    why: str
    label: str | None = None

    def describe(self) -> str:
        name = f" ({self.label})" if self.label else ""
        return (f"task {self.task}{name} in group {self.group} (lane {self.lane}) started at {to_iso(self.start)} "
                f"without a governor release: {self.why}")

    def to_dict(self) -> dict[str, Any]:
        return {"task": self.task, "group": self.group, "lane": self.lane, "label": self.label,
                "start": to_iso(self.start), "why": self.why}


@dataclass(frozen=True)
class ReleaseLog:
    """What the run-mode rows of a decision log say about releases."""

    since: datetime | None  # the first run-mode row; None: the governor never ran in run mode
    released: Mapping[int, tuple[datetime, ...]]  # task id -> when the governor released it (the call succeeded)
    held: Mapping[int, tuple[tuple[datetime, str, tuple[str, ...]], ...]]  # task id -> its holds and skips, oldest first
    noted: frozenset[int] = frozenset()  # tasks the run loop already wrote an ``unreleased`` row for


def read_release_log(records: Iterable[Mapping[str, Any]]) -> ReleaseLog:
    """Read the run-mode rows. Rows of other modes and rows without a readable time are ignored."""
    since: datetime | None = None
    released: dict[int, list[datetime]] = {}
    held: dict[int, list[tuple[datetime, str, tuple[str, ...]]]] = {}
    noted: set[int] = set()
    for row in records:
        if not isinstance(row, Mapping) or row.get("mode") != RUN:
            continue
        try:
            at = from_iso(str(row.get("at")))
        except (TypeError, ValueError):
            continue
        if since is None or at < since:
            since = at
        task = row.get("task")
        if not isinstance(task, int) or isinstance(task, bool):
            continue
        if row.get("event") == EVENT:
            noted.add(task)
            continue
        decision = row.get("decision")
        if row.get("event") or not isinstance(decision, str):
            continue
        if decision == RELEASE:
            if row.get("taken"):
                released.setdefault(task, []).append(at)
            continue
        reasons = row.get("reasons") or ()
        reasons = tuple(str(reason) for reason in reasons) if isinstance(reasons, (list, tuple)) else (str(reasons),)
        held.setdefault(task, []).append((at, decision, reasons))
    return ReleaseLog(since, {task: tuple(sorted(times)) for task, times in released.items()},
                      {task: tuple(sorted(rows, key=lambda item: item[0])) for task, rows in held.items()}, frozenset(noted))


def judge(task: ExternalTask, lane: str, log: ReleaseLog, since: datetime | None = None,
          released: Iterable[int] = (), last: tuple[str, Sequence[str]] | None = None) -> Unreleased | None:
    """``Unreleased`` when the task started in run-mode time without a release, else ``None``.

    ``released`` holds task ids the caller knows the governor released, and ``last`` the last
    hold or skip it gave the task as ``(decision, reasons)`` (the running governor's own
    memory, newer than the log it read at its start); ``since`` narrows the window (``--since``)."""
    start = task.start
    if start is None or log.since is None or start <= log.since or (since is not None and start < since):
        return None
    if task.id in set(released) or any(at <= start for at in log.released.get(task.id, ())):
        return None
    return Unreleased(task.id, task.group, lane, start, _why(task, log, last), task.label)


def started_without_release(
    records: Iterable[Mapping[str, Any]],
    tasks: Iterable[ExternalTask],
    groups: Mapping[str, str],
    *,
    since: datetime | None = None,
) -> tuple[Unreleased, ...]:
    """Every task of a governed group (``groups``: queue group -> lane) that started after the
    governor first ran in run mode and has no release at or before its start in ``records``."""
    log = read_release_log(records)
    found = [judge(task, groups[task.group], log, since) for task in tasks if task.group in groups]
    return tuple(sorted((item for item in found if item is not None), key=lambda item: (item.start, item.task)))


def render(items: Sequence[Unreleased]) -> list[str]:
    """Lines for a report: a heading and one line per task; nothing when there is none."""
    if not items:
        return []
    return ["Started without release (the governor was in run mode and did not release these):",
            *(f"  - {item.describe()}" for item in items)]


def _why(task: ExternalTask, log: ReleaseLog, last: tuple[str, Sequence[str]] | None = None) -> str:
    start = task.start
    assert start is not None
    if last is None:
        before = [row for row in log.held.get(task.id, ()) if row[0] <= start]
        if not before:
            return NEVER_SEEN
        _, decision, reasons = before[-1]
    else:
        decision, reasons = last
    if any("enqueues it by itself" in reason for reason in reasons):
        return DELAYED
    said = "; ".join(reasons) if reasons else "no reason recorded"
    return (f"the governor last said {decision} ({said}); it was started outside the governor, by hand or by the "
            f"queue's own scheduler")
