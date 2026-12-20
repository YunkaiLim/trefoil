"""Short owner reports, their delivery hook, and the idle-lane watchdog.

``build_report`` is a pure function. It reads the governor's decision-log rows, a
summary of the external queue's tasks and the quota state per lane, and returns a
``Report``: Markdown for a person plus a plain dict for tools. It says what finished
since the last report, what is held and why, what failed and in which failure class,
which lanes sit idle with quota left, how much quota is left and when it resets, and
suggestions. Suggestions never act: full power always needs the owner's confirmation
(D40).

``IdleWatchdog`` turns repeated idle checks into one event per idle episode, so a
lane that stays idle across many ticks is reported once, not once per tick.

``deliver`` writes the report and runs an optional hook command with the report's
path. The hook runs without a shell; a failing hook is reported, never raised.
"""

from __future__ import annotations

import json
import math
import shlex
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any

from trefoil import danger, debt
from trefoil.danger import DangerSettings
from trefoil.debt import DebtItem, DebtSettings
from trefoil.config import Config, load_extension_table
from trefoil.quota import QuotaState

TASK_STATES = ("running", "paused", "queued", "held", "stashed", "scheduled", "done", "failed")
WAITING_STATES = ("queued", "held", "stashed", "paused")  # a lane's backlog
# the per-lane counts, in report order. "scheduled": delayed in the queue (`pueue add --delay`), which
# enqueues it by itself at its time; not held, and not part of the backlog (issue 49)
COUNT_STATES = ("running", "paused", "held", "stashed", "queued", "scheduled")
_STATE_ALIASES = {
    "waiting": "queued",
    "success": "done",
    "finished": "done",
    "passed": "done",
    "killed": "failed",
    "error": "failed",
}
FINISH_DECISIONS = ("finished", "done")
FAIL_DECISIONS = ("failed",)
HOLD_DECISIONS = ("hold", "held", "skip")  # a skipped task (refused by a guard) waits for the owner too
ACTIVE_DECISIONS = ("release", "released", "start", "started", "claim", "claimed") + FINISH_DECISIONS + FAIL_DECISIONS
UNKNOWN_CLASS = "unknown"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ReportError(ValueError):
    """Raised with every problem found in the ``[report]`` table or in report inputs."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class ReportSettings:
    """The ``[report]`` table. Every key has a default."""

    idle_minutes: float = 10.0  # a lane idle longer than this (free slot, quota left) is reported
    suggest_reset_minutes: float = 60.0  # a window resetting within this many minutes...
    suggest_unused_percent: float = 50.0  # ...with at least this share unused gets a full-power suggestion
    every_minutes: float = 0.0  # report period for a timer such as ``gov run``; 0 = only on demand
    hook: tuple[str, ...] = ()  # command run with the report path; ``{path}`` marks where it goes
    hook_timeout_s: float = 60.0
    dir: str = ".trefoil/reports"  # relative to the project root
    first_window_hours: float = 24.0  # the first report covers this many hours; 0 = everything on record
    list_limit: int = 30  # lines per list in the Markdown report, then "and N more"; 0 = no limit
    danger: DangerSettings = DangerSettings()  # danger_* keys: memory alerts (trefoil.danger)
    debt: DebtSettings = DebtSettings()  # debt_* keys: finished work nobody reviewed (trefoil.debt)

    @classmethod
    def from_table(cls, table: Mapping[str, Any]) -> "ReportSettings":
        """Validate a raw ``[report]`` table. Raises ``ReportError`` listing every problem."""
        problems: list[str] = []
        if not isinstance(table, Mapping):
            raise ReportError(["[report] must be a table"])
        known = {"idle_minutes", "suggest_reset_minutes", "suggest_unused_percent", "every_minutes", "hook",
                 "hook_timeout_s", "dir", "first_window_hours", "list_limit",
                 *danger.KEYS, *debt.KEYS}
        for key in table:
            if key not in known:
                problems.append(f"[report] unknown key {key!r}")
        values: dict[str, Any] = {}
        for key in ("idle_minutes", "suggest_reset_minutes", "suggest_unused_percent", "every_minutes", "hook_timeout_s",
                    "first_window_hours"):
            if key not in table:
                continue
            value = table[key]
            positive = key == "hook_timeout_s"
            if not _is_number(value) or not math.isfinite(value) or value < 0 or (positive and value == 0):
                problems.append(f"[report] {key} must be a {'positive number' if positive else 'number of 0 or more'}")
            elif key == "suggest_unused_percent" and value > 100:
                problems.append("[report] suggest_unused_percent must be between 0 and 100")
            else:
                values[key] = float(value)
        if "hook" in table:
            hook = table["hook"]
            if isinstance(hook, str):
                parts = split_command(hook)
                if not parts:
                    problems.append("[report] hook must not be empty")
                values["hook"] = tuple(parts)
            elif isinstance(hook, list) and hook and all(isinstance(part, str) and part for part in hook):
                values["hook"] = tuple(hook)
            else:
                problems.append("[report] hook must be a command line or a non-empty list of arguments")
        if "list_limit" in table:
            limit = table["list_limit"]
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
                problems.append("[report] list_limit must be a whole number of 0 or more")
            else:
                values["list_limit"] = limit
        if "dir" in table:
            if not isinstance(table["dir"], str) or not table["dir"].strip():
                problems.append("[report] dir must be a path")
            else:
                values["dir"] = table["dir"].strip()
        values["danger"] = danger.settings_from_table(table, problems)
        values["debt"] = debt.settings_from_table(table, problems)
        if problems:
            raise ReportError(problems)
        return cls(**values)


def load_settings(root: Path) -> ReportSettings:
    """Read ``[report]`` from ``<root>/trefoil.toml``; defaults when it is missing."""
    return ReportSettings.from_table(load_extension_table(root, "report"))


def report_since(now: datetime, last: datetime | None, settings: ReportSettings = ReportSettings(), *,
                 first: bool = False) -> datetime | None:
    """Where a report starts. With no earlier report on record, or for the first report a
    process writes (``first``), the last ``first_window_hours``, but never before the previous
    report; later reports start at the previous report. ``None`` (everything on record) only
    when there is no previous report and ``first_window_hours`` is 0."""
    _require_aware(now, "now")
    window = now - timedelta(hours=settings.first_window_hours) if settings.first_window_hours > 0 else None
    if last is None:
        return window
    if first and window is not None:
        return max(last, window)
    return last


@dataclass(frozen=True)
class TaskSummary:
    """One external task as the report sees it."""

    id: str
    lane: str
    state: str  # one of TASK_STATES
    label: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    failure_class: str | None = None
    reasons: tuple[str, ...] = ()  # why it is held, when it is
    scheduled_at: datetime | None = None  # a scheduled task: when the queue enqueues it by itself

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "TaskSummary":
        """Build from a plain dict. Raises ``ReportError`` listing every problem."""
        problems: list[str] = []
        task_id = data.get("id", data.get("task"))
        if task_id is None or isinstance(task_id, bool) or str(task_id).strip() == "":
            problems.append("task needs an id")
        lane = data.get("lane", "")
        if not isinstance(lane, str):
            problems.append(f"task {task_id}: lane must be text")
            lane = ""
        state = _state(data.get("state"))
        if state is None:
            problems.append(f"task {task_id}: state must be one of {', '.join(TASK_STATES)} (got {data.get('state')!r})")
        moments = {}
        for key in ("started_at", "finished_at", "scheduled_at"):
            raw = data.get(key)
            moments[key] = _moment(raw)
            if raw is not None and moments[key] is None:
                problems.append(f"task {task_id}: {key} must be an ISO-8601 time with a UTC offset")
        reasons = data.get("reasons", ())
        if isinstance(reasons, str):
            reasons = (reasons,)
        if not isinstance(reasons, (list, tuple)) or not all(isinstance(item, str) for item in reasons):
            problems.append(f"task {task_id}: reasons must be a list of text")
            reasons = ()
        failure_class = data.get("failure_class", data.get("class"))
        if failure_class is not None and not isinstance(failure_class, str):
            problems.append(f"task {task_id}: failure_class must be text")
        if problems:
            raise ReportError(problems)
        return cls(
            id=str(task_id).strip(),
            lane=lane.strip(),
            state=state,
            label=str(data.get("label") or ""),
            started_at=moments["started_at"],
            finished_at=moments["finished_at"],
            failure_class=failure_class or None,
            reasons=tuple(reasons),
            scheduled_at=moments["scheduled_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        data = {
            "id": self.id,
            "lane": self.lane,
            "state": self.state,
            "label": self.label,
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at),
            "failure_class": self.failure_class,
            "reasons": list(self.reasons),
        }
        if self.scheduled_at is not None:
            data["scheduled_at"] = _iso(self.scheduled_at)
        return data


@dataclass(frozen=True)
class IdleLane:
    """A lane with a free slot and no known quota exhaustion."""

    lane: str
    idle_minutes: float | None  # None: no activity on record
    last_active: datetime | None
    quota_left_percent: float | None  # None: no quota window known for the lane
    backlog: int  # tasks of the lane that are queued or held
    scheduled: int = 0  # tasks the queue enqueues by itself later (delayed); not part of the backlog
    next_scheduled: datetime | None = None  # the earliest of those

    @property
    def message(self) -> str:
        idle = "idle, no activity on record" if self.idle_minutes is None else f"idle {self.idle_minutes:.0f} min"
        quota = "quota unknown" if self.quota_left_percent is None else f"{self.quota_left_percent:.0f}% quota left"
        # an empty backlog is the case the owner has to act on: nothing will start by itself
        if self.backlog:
            backlog = f"{self.backlog} waiting"
        elif self.scheduled:
            backlog = f"nothing ready to run, {self.scheduled_text}"
        else:
            backlog = "queue empty, refill needed"
        return f"lane {self.lane} {idle}, {quota}, {backlog}"

    @property
    def scheduled_text(self) -> str:
        """``2 scheduled (next at ...)``: delayed tasks the queue enqueues by itself."""
        when = f" (next at {_short(_iso(self.next_scheduled))})" if self.next_scheduled is not None else ""
        return f"{self.scheduled} scheduled{when}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane": self.lane,
            "idle_minutes": None if self.idle_minutes is None else round(self.idle_minutes, 1),
            "last_active": _iso(self.last_active),
            "quota_left_percent": None if self.quota_left_percent is None else round(self.quota_left_percent, 1),
            "backlog": self.backlog,
            "scheduled": self.scheduled,
            "next_scheduled": _iso(self.next_scheduled),
            "message": self.message,
        }


@dataclass(frozen=True)
class Report:
    markdown: str
    data: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def to_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(dict(self.data)))


@dataclass(frozen=True)
class Delivery:
    path: Path
    json_path: Path
    command: tuple[str, ...] = ()  # the hook as run, empty when there is none
    returncode: int | None = None
    note: str = ""  # what went wrong with the hook, if anything

    @property
    def ok(self) -> bool:
        return not self.command or self.returncode == 0


def build_report(
    decision_log_rows: Iterable[Mapping[str, Any]],
    external_tasks_summary: Iterable[TaskSummary | Mapping[str, Any]] | Mapping[str, Any],
    quota_states: Mapping[str, QuotaState],
    suggestions: Iterable[Any],
    now: datetime,
    *,
    since: datetime | None = None,
    settings: ReportSettings = ReportSettings(),
    config: Config | None = None,
    lanes: Iterable[str] | None = None,
    retries: Mapping[str, str] | None = None,
    superseded: Mapping[str, str] | None = None,
) -> Report:
    """Assemble the report. Pure: reads nothing and writes nothing.

    ``decision_log_rows`` are dicts with ``time`` (ISO-8601 with offset), ``task``,
    ``lane``, ``decision`` (``release``, ``hold``, ``finished``, ``failed``, ...),
    ``reasons`` and, for failures, ``class``. A row with ``taken: false`` (a release
    shadow mode only logged) is not lane activity. ``at``/``ts``, ``task_id``/``id``
    and ``action``/``event`` are accepted as aliases. Rows that cannot be read are skipped
    and counted in the notes. ``external_tasks_summary`` holds ``TaskSummary`` objects
    or dicts (or a dict with a ``tasks`` list). ``suggestions`` are text or objects with a
    ``message`` (such as the planner's); the report adds its own. ``since`` is the time of the last
    report; without it everything in the inputs counts. ``config`` leaves disabled
    lanes out of the idle list; ``lanes`` names the lanes to watch (default: every
    lane seen in the inputs). ``retries`` (task id -> how it links to the other attempts
    of the same work) is shown beside the task; a failed task in ``superseded`` (task id
    -> what made it good) is listed as superseded, not as an open failure (D76)."""
    _require_aware(now, "now")
    if since is not None:
        _require_aware(since, "since")
    decision_log_rows = list(decision_log_rows or ())
    rows, skipped = _read_rows(decision_log_rows)
    cap_changes = _scale_changes(decision_log_rows, since)
    tasks = _tasks(external_tasks_summary)
    known = {task.id: task for task in tasks}
    latest: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        if row["task"]:
            latest[row["task"]] = row

    def recent(moment: datetime | None) -> bool:
        return since is None or (moment is not None and moment >= since)

    finished = [task for task in tasks if task.state == "done" and recent(task.finished_at)]
    failed = [task for task in tasks if task.state == "failed" and recent(task.finished_at)]
    for row in rows:
        if row["task"] in known or not recent(row["time"]):
            continue
        if row["decision"] in FINISH_DECISIONS and row["task"] not in {t.id for t in finished}:
            finished.append(_from_row(row, "done"))
        elif row["decision"] in FAIL_DECISIONS and row["task"] not in {t.id for t in failed}:
            failed.append(_from_row(row, "failed"))
    for index, task in enumerate(failed):
        row = latest.get(task.id)
        if task.failure_class is None and row is not None and row["class"]:
            failed[index] = replace(task, failure_class=row["class"])

    held: list[TaskSummary] = []
    scheduled: list[TaskSummary] = []
    queued = 0
    counts: dict[str, dict[str, int]] = {name: dict.fromkeys(COUNT_STATES, 0) for name in (lanes or ())}
    for task in tasks:
        if task.state not in COUNT_STATES:
            continue
        if task.state == "scheduled":  # the queue enqueues it by itself: neither held nor waiting (issue 49)
            counts.setdefault(task.lane, dict.fromkeys(COUNT_STATES, 0))["scheduled"] += 1
            scheduled.append(task)
            continue
        row = latest.get(task.id)
        reasons = task.reasons or (row["reasons"] if row is not None and row["decision"] in HOLD_DECISIONS else ())
        if task.state in ("running", "paused"):
            column = task.state
        elif task.state == "held" or reasons:
            column = "held"
        else:
            column = task.state  # stashed or queued, with no hold on record
        counts.setdefault(task.lane, dict.fromkeys(COUNT_STATES, 0))[column] += 1
        if task.state == "held" or (reasons and task.state != "running"):
            held.append(replace(task, reasons=tuple(reasons)))  # a paused task waiting to resume says why too
        elif task.state == "queued":
            queued += 1
    for task_id, row in latest.items():
        if task_id not in known and row["decision"] in HOLD_DECISIONS:
            held.append(_from_row(row, "held"))

    idle = [lane for lane in _idle_lanes(tasks, rows, quota_states, now, config, lanes, since)
            if lane.idle_minutes is None or lane.idle_minutes > settings.idle_minutes]
    running: dict[str, int] = {}
    for task in tasks:
        if task.state == "running":
            running[task.lane] = running.get(task.lane, 0) + 1

    quota = [_quota_entry(state, now) for _, state in sorted(quota_states.items())]
    all_suggestions = list(dict.fromkeys(
        [text for text in (_suggestion_text(item) for item in suggestions) if text]
        + _quota_suggestions(quota_states, now, settings)
        + _idle_suggestions(idle)
    ))
    notes = []
    if skipped:
        notes.append(f"{skipped} decision-log row(s) skipped: no readable time or decision")

    superseded = dict(superseded or {})
    replaced = [task for task in failed if task.id in superseded]
    failed = [task for task in failed if task.id not in superseded]
    by_class: dict[str, list[str]] = {}
    for task in failed:
        by_class.setdefault(task.failure_class or UNKNOWN_CLASS, []).append(task.id)
    data = {
        "generated_at": _iso(now),
        "since": _iso(since),
        "finished": [task.to_dict() for task in finished],
        "held": [task.to_dict() for task in held],
        "scheduled": [task.to_dict() for task in sorted(scheduled, key=lambda item: item.scheduled_at or now)],
        "failed": [task.to_dict() for task in failed],
        "failed_by_class": {name: by_class[name] for name in sorted(by_class)},
        "superseded": [{**task.to_dict(), "superseded_by": superseded[task.id]} for task in replaced],
        "retries": {key: value for key, value in sorted((retries or {}).items()) if value},
        "queued": queued,
        "running": dict(sorted(running.items())),
        "lanes": {name: counts[name] for name in sorted(counts)},
        "idle": [lane.to_dict() for lane in idle],
        "quota": quota,
        "lane_caps": cap_changes,
        "suggestions": all_suggestions,
        "notes": notes,
    }
    return Report(markdown=_render(data, finished, held, failed, idle, settings.list_limit, replaced),
                  data=MappingProxyType(data))


def idle_lanes(
    tasks: Iterable[TaskSummary | Mapping[str, Any]],
    quota_states: Mapping[str, QuotaState],
    now: datetime,
    *,
    decision_log_rows: Iterable[Mapping[str, Any]] = (),
    config: Config | None = None,
    lanes: Iterable[str] | None = None,
    since: datetime | None = None,
) -> tuple[IdleLane, ...]:
    """Lanes that have nothing running, a free slot and quota left, however long they
    have been idle. A lane is active at the latest start, finish or release seen for it;
    with no activity on record the idle time counts from ``since`` when given."""
    rows, _ = _read_rows(decision_log_rows)
    return _idle_lanes(_tasks(tasks), rows, quota_states, now, config, lanes, since)


def _idle_lanes(
    task_list: Sequence[TaskSummary],
    rows: Sequence[Mapping[str, Any]],
    quota_states: Mapping[str, QuotaState],
    now: datetime,
    config: Config | None,
    lanes: Iterable[str] | None,
    since: datetime | None,
) -> tuple[IdleLane, ...]:
    _require_aware(now, "now")
    names = list(dict.fromkeys(lanes)) if lanes is not None else sorted(
        {name for name in quota_states} | {t.lane for t in task_list if t.lane} | {r["lane"] for r in rows if r["lane"]}
    )
    result: list[IdleLane] = []
    for name in names:
        if config is not None:
            lane = config.lane(name)
            if lane is not None and not lane.enabled:
                continue
        lane_tasks = [task for task in task_list if task.lane == name]
        if any(task.state == "running" for task in lane_tasks):
            continue
        state = quota_states.get(name)
        left = None
        if state is not None:
            if state.remaining_minutes <= 0:
                continue  # exhausted until reset: waiting is right
            left = 100.0 if state.budget_minutes <= 0 else 100.0 * state.remaining_minutes / state.budget_minutes
        moments = [m for task in lane_tasks for m in (task.started_at, task.finished_at) if m is not None]
        moments += [row["time"] for row in rows
                    if row["lane"] == name and row["decision"] in ACTIVE_DECISIONS and row["taken"]]
        moments = [m for m in moments if m <= now]
        last_active = max(moments) if moments else since
        minutes = None if last_active is None else max(0.0, (now - last_active).total_seconds() / 60.0)
        backlog = sum(1 for task in lane_tasks if task.state in WAITING_STATES)
        later = sorted(task.scheduled_at for task in lane_tasks if task.state == "scheduled" and task.scheduled_at)
        result.append(IdleLane(name, minutes, max(moments) if moments else None, left, backlog,
                               scheduled=sum(1 for task in lane_tasks if task.state == "scheduled"),
                               next_scheduled=later[0] if later else None))
    return tuple(result)


@dataclass(frozen=True)
class IdleEvent:
    lane: str
    at: datetime
    idle_minutes: float
    quota_left_percent: float | None
    backlog: int
    message: str

    @property
    def line(self) -> str:
        """One ops-log line: the wall-clock time, then the message."""
        return f"{self.at.isoformat(timespec='seconds')} {self.message}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane": self.lane,
            "at": _iso(self.at),
            "idle_minutes": round(self.idle_minutes, 1),
            "quota_left_percent": None if self.quota_left_percent is None else round(self.quota_left_percent, 1),
            "backlog": self.backlog,
            "message": self.message,
        }


class IdleWatchdog:
    """Emits one event per idle episode of a lane.

    An episode starts at the lane's last activity (or, with none on record, when the
    watchdog first saw it idle) and ends when the lane runs something, runs out of
    quota, or shows newer activity. The event fires on the first check after the lane
    has been idle for more than ``idle_minutes``; later checks in the same episode
    stay quiet."""

    def __init__(self, idle_minutes: float = 10.0):
        if not _is_number(idle_minutes) or not math.isfinite(idle_minutes) or idle_minutes < 0:
            raise ValueError("idle_minutes must be a number of 0 or more")
        self.idle_minutes = float(idle_minutes)
        self._first_seen: dict[str, datetime] = {}
        self._reported: dict[str, datetime] = {}  # lane -> start of the episode already reported

    def check(self, candidates: Iterable[IdleLane], now: datetime) -> tuple[IdleEvent, ...]:
        """``candidates`` are the lanes idle right now, as from ``idle_lanes``."""
        _require_aware(now, "now")
        events: list[IdleEvent] = []
        seen: set[str] = set()
        for lane in candidates:
            seen.add(lane.lane)
            start = lane.last_active or self._first_seen.setdefault(lane.lane, now)
            if lane.last_active is not None:
                self._first_seen.pop(lane.lane, None)
            minutes = max(0.0, (now - start).total_seconds() / 60.0)
            if minutes <= self.idle_minutes or self._reported.get(lane.lane) == start:
                continue
            self._reported[lane.lane] = start
            shown = replace(lane, idle_minutes=minutes)
            events.append(IdleEvent(lane.lane, now, minutes, lane.quota_left_percent, lane.backlog, shown.message))
        for name in set(self._first_seen) - seen:
            del self._first_seen[name]
        for name in set(self._reported) - seen:
            del self._reported[name]
        return tuple(events)

    def observe(
        self,
        tasks: Iterable[TaskSummary | Mapping[str, Any]],
        quota_states: Mapping[str, QuotaState],
        now: datetime,
        **kwargs: Any,
    ) -> tuple[IdleEvent, ...]:
        """``idle_lanes`` then ``check`` in one call; keyword arguments go to ``idle_lanes``."""
        return self.check(idle_lanes(tasks, quota_states, now, **kwargs), now)


def append_ops_log(path: Path, events: Iterable[IdleEvent]) -> int:
    """Append one line per event to an ops log. Returns the number of lines written."""
    lines = [event.line for event in events]
    if lines:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("".join(line + "\n" for line in lines))
    return len(lines)


def report_path(directory: Path, now: datetime) -> Path:
    """``<directory>/report-YYYYmmddTHHMMSSZ.md`` for a report made at ``now``."""
    _require_aware(now, "now")
    return Path(directory) / f"report-{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}.md"


def deliver_idle(events: Sequence[IdleEvent], root: Path, settings: ReportSettings) -> Delivery:
    """Batch new idle episodes without overwriting a periodic report or advancing its cursor."""
    at = events[0].at
    path = report_path(root / settings.dir, at)
    path = path.with_name(f"idle-{path.name}")
    lines = ["# Empty queue: refill needed", "", *(f"- {event.message}" for event in events), "",
             "Each lane above has a free slot and nothing queued or stashed for it. Queue the next job for each.", ""]
    short = Report("\n".join(lines), {"at": _iso(at), "idle": [event.to_dict() for event in events]})
    return deliver(short, settings.hook, path=path, timeout_s=settings.hook_timeout_s)


def deliver_debt(items: Sequence[DebtItem], at: datetime, root: Path, settings: ReportSettings) -> Delivery:
    """One short report for the tasks that became acceptance debt in a tick, next to the
    periodic reports and through the same hook. The periodic cursor is left alone."""
    path = report_path(root / settings.dir, at)
    path = path.with_name(f"debt-{path.name}")
    lines = ["# Finished work waiting for review", "", *(f"- {item.describe()}" for item in items), "",
             "Review each one, then put a review marker in its task folder "
             f"({', '.join(settings.debt.markers)}).", ""]
    short = Report("\n".join(lines), {"at": _iso(at), "debt": [item.to_dict() for item in items]})
    return deliver(short, settings.hook, path=path, timeout_s=settings.hook_timeout_s)


def deliver(
    report: Report,
    hook_command: str | Sequence[str] | None = None,
    run: Callable[..., Any] = subprocess.run,
    *,
    path: Path,
    timeout_s: float = 60.0,
) -> Delivery:
    """Write the report to ``path`` (Markdown) and ``path`` with ``.json``, then run the
    hook, if any, with the Markdown path. ``{path}`` in an argument is replaced by the
    path; without it the path is appended. The hook runs without a shell. A hook that
    is missing, times out or exits non-zero is reported in ``Delivery.note``."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    json_path = path.with_suffix(".json")
    path.write_text(report.markdown, encoding="utf-8", newline="\n")
    json_path.write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    if hook_command is None or (isinstance(hook_command, str) and not hook_command.strip()):
        return Delivery(path, json_path)
    parts = split_command(hook_command) if isinstance(hook_command, str) else [str(part) for part in hook_command]
    if not parts:
        return Delivery(path, json_path)
    text = str(path)
    argv = [part.replace("{path}", text) for part in parts]
    if not any("{path}" in part for part in parts):
        argv.append(text)
    command = tuple(argv)
    try:
        completed = run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            creationflags=_NO_WINDOW,
        )
    except FileNotFoundError:
        return Delivery(path, json_path, command, None, f"report hook not found: {argv[0]}")
    except subprocess.TimeoutExpired:
        return Delivery(path, json_path, command, None, f"report hook did not finish within {timeout_s:g} s")
    except Exception as exc:
        return Delivery(path, json_path, command, None, f"report hook could not run: {exc}")
    note = ""
    if completed.returncode != 0:
        detail = _first_line(completed.stderr) or _first_line(completed.stdout) or "no output"
        note = f"report hook exited with code {completed.returncode}: {detail}"
    return Delivery(path, json_path, command, completed.returncode, note)


def split_command(text: str) -> list[str]:
    """Split a command line into arguments without a shell. Quotes group words and are
    removed; backslashes are kept, so Windows paths survive."""
    try:
        parts = shlex.split(text, posix=False)
    except ValueError:
        parts = text.split()
    return [part[1:-1] if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'" else part for part in parts]


# --- rendering --------------------------------------------------------------------


def _render(data: Mapping[str, Any], finished, held, failed, idle, limit: int = 0, replaced=()) -> str:
    links = data.get("retries") or {}

    def linked(text: str, task: TaskSummary) -> str:
        """The line, and under it how the task links to the other attempts of the same work."""
        return f"{text}\n  - {links[task.id]}" if task.id in links else text

    lines = [f"# Trefoil report {_short(data['generated_at'])}", ""]
    lines.append(f"Since {_short(data['since'])}." if data["since"] else "Everything on record.")
    lines += ["", "## Now", ""]
    lanes = data["lanes"]
    if lanes:
        # the scheduled column only when a lane has a delayed task (the JSON always has it)
        columns = [name for name in COUNT_STATES
                   if name != "scheduled" or any(counts.get(name) for counts in lanes.values())]
        lines += ["| lane | " + " | ".join(columns) + " |", "| --- " * (len(columns) + 1) + "|"]
        lines += [f"| {lane or '?'} | " + " | ".join(str(counts[name]) for name in columns) + " |"
                  for lane, counts in lanes.items()]
        if len(lanes) > 1:
            totals = [str(sum(counts[name] for counts in lanes.values())) for name in columns]
            lines.append("| all | " + " | ".join(totals) + " |")
        lines += ["", "Held: waiting with a reason on record (a guard refusal too); stashed and queued: no hold on record"
                  + ("; scheduled: delayed, the queue enqueues them by itself." if "scheduled" in columns else ".")]
        for item in data.get("scheduled") or ():
            lines.append(f"- scheduled: {item['id']} [{item['lane'] or '?'}]" + (f" {item['label']}" if item["label"] else "")
                         + f", enqueued by the queue at {_short(item.get('scheduled_at'))}")
    else:
        lines.append("No unfinished tasks in the queue.")
    lines.append("")

    oldest = datetime.min.replace(tzinfo=timezone.utc)
    newest_first = sorted(finished, key=lambda task: task.finished_at or oldest, reverse=True)
    lines.append(f"## Finished ({len(finished)})")
    lines += _capped([linked(f"- {_task_line(task)}" + (f", finished {_short(_iso(task.finished_at))}"
                                                        if task.finished_at else ""), task)
                      for task in newest_first], limit) or ["- none"]
    lines += ["", f"## Held ({len(held)})"]
    lines += _capped([linked(f"- {_task_line(task)}" + (" (paused)" if task.state == "paused" else "") + ": "
                             + ("; ".join(task.reasons) or "no reason recorded"), task) for task in held], limit) or ["- none"]
    lines += ["", f"## Failed ({len(failed)})"]
    if failed:
        for name in data["failed_by_class"]:
            members = [task for task in failed if (task.failure_class or UNKNOWN_CLASS) == name]
            listed = members[:limit] if limit else members
            shown = ", ".join(_task_line(task) for task in listed)
            more = len(members) - limit if limit and len(members) > limit else 0
            lines.append(f"- {name}: {shown}" + (f" and {more} more" if more else ""))
            lines += [f"  - {task.id}: {links[task.id]}" for task in listed if task.id in links]
    else:
        lines.append("- none")
    if replaced:
        by = {item["id"]: item["superseded_by"] for item in data["superseded"]}
        lines += ["", f"## Superseded ({len(replaced)})"]
        lines += _capped([linked(f"- {_task_line(task)}: {task.failure_class or UNKNOWN_CLASS}, superseded by {by[task.id]}",
                                 task) for task in replaced], limit)
    lines += ["", f"## Idle lanes ({len(idle)})"]
    lines += [f"- {lane.message}" for lane in idle] or ["- none"]
    if data["quota"]:
        lines += ["", "## Quota", "", "| lane | left | budget | resets | in |", "| --- | --- | --- | --- | --- |"]
        for entry in data["quota"]:
            lines.append(
                f"| {entry['lane']} | {entry['left_minutes']:g} min ({entry['left_percent']:.0f}%) | "
                f"{entry['budget_minutes']:g} min | {_short(entry['resets_at'])} | {entry['minutes_to_reset']:.0f} min |"
            )
    if data["lane_caps"]:
        lines += ["", f"## Lane caps ({len(data['lane_caps'])} changes)"]
        for change in data["lane_caps"]:
            before = "start" if change["previous"] is None else change["previous"]
            lines.append(f"- {_short(change['at'])} {change['lane']}: {before} -> {change['cap']} "
                         f"(max_parallel {change['max_parallel']}, {change['mode']}): {change['why']}")
    if data["suggestions"]:
        lines += ["", "## Suggestions"]
        lines += [f"- {text}" for text in data["suggestions"]]
    if data["notes"]:
        lines += ["", "## Notes"]
        lines += [f"- {text}" for text in data["notes"]]
    return "\n".join(lines) + "\n"


def _capped(lines: list[str], limit: int) -> list[str]:
    """At most ``limit`` lines, then one line saying how many more there are (0 = all)."""
    if not limit or len(lines) <= limit:
        return lines
    return lines[:limit] + [f"- and {len(lines) - limit} more (every one is in the JSON report)"]


def _scale_changes(rows: Iterable[Any], since: datetime | None) -> list[dict[str, Any]]:
    """The governor's ``event: scale`` rows (lane caps that follow free memory) since the last report."""
    changes = []
    for row in rows:
        if not isinstance(row, Mapping) or row.get("event") != "scale" or not isinstance(row.get("lane"), str):
            continue
        moment = _moment(_first(row, "time", "at", "ts"))
        if moment is None or (since is not None and moment < since):
            continue
        changes.append({"at": _iso(moment), "lane": row["lane"], "mode": str(row.get("mode") or "?"),
                        "previous": row.get("previous"), "cap": row.get("cap"),
                        "max_parallel": row.get("max_parallel"), "why": str(row.get("why") or "")})
    changes.sort(key=lambda change: change["at"])
    return changes


def _task_line(task: TaskSummary) -> str:
    text = f"{task.id} [{task.lane or '?'}]"
    return f"{text} {task.label}" if task.label else text


def _quota_entry(state: QuotaState, now: datetime) -> dict[str, Any]:
    left = state.remaining_minutes
    percent = 100.0 if state.budget_minutes <= 0 else 100.0 * left / state.budget_minutes
    return {
        "lane": state.lane,
        "left_minutes": round(left, 1),
        "left_percent": round(percent, 1),
        "budget_minutes": round(state.budget_minutes, 1),
        "used_minutes": round(state.used_minutes, 1),
        "resets_at": _iso(state.window_end),
        "minutes_to_reset": round(state.minutes_to_reset(now), 1),
        "source": state.source,
    }


def _quota_suggestions(quota_states: Mapping[str, QuotaState], now: datetime, settings: ReportSettings) -> list[str]:
    result = []
    for name, state in sorted(quota_states.items()):
        if state.budget_minutes <= 0:
            continue
        unused = 100.0 * state.remaining_minutes / state.budget_minutes
        to_reset = state.minutes_to_reset(now)
        if 0 < to_reset <= settings.suggest_reset_minutes and unused >= settings.suggest_unused_percent and unused > 0:
            result.append(
                f"lane {name}: window resets in {to_reset:.0f} min with {unused:.0f}% unused; "
                "consider full power (needs your confirmation)"
            )
    return result


def _idle_suggestions(idle: Sequence[IdleLane]) -> list[str]:
    result = []
    for lane in idle:
        how_long = "with no activity on record" if lane.idle_minutes is None else f"for {lane.idle_minutes:.0f} min"
        if lane.backlog:
            result.append(f"lane {lane.lane} has been idle {how_long} with {lane.backlog} waiting: check why they are held")
        elif lane.scheduled:  # delayed copies start by themselves; nothing is held (issue 49)
            result.append(f"lane {lane.lane} has been idle {how_long} with nothing ready to run: {lane.scheduled_text}, "
                          f"enqueued by the queue itself; queue its next job if it should not wait")
        else:
            result.append(f"lane {lane.lane} has been idle {how_long} and nothing is queued: queue its next job")
    return result


# --- input helpers ------------------------------------------------------------------


def _tasks(summary: Any) -> list[TaskSummary]:
    if isinstance(summary, Mapping):
        summary = summary.get("tasks", ())
    tasks: list[TaskSummary] = []
    problems: list[str] = []
    for item in summary or ():
        if isinstance(item, TaskSummary):
            tasks.append(item)
        elif isinstance(item, Mapping):
            try:
                tasks.append(TaskSummary.from_mapping(item))
            except ReportError as exc:
                problems.extend(exc.problems)
        else:
            problems.append(f"task summary entries must be TaskSummary or dicts (got {type(item).__name__})")
    if problems:
        raise ReportError(problems)
    return tasks


def _read_rows(rows: Iterable[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    result: list[dict[str, Any]] = []
    skipped = 0
    for row in rows or ():
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        moment = _moment(_first(row, "time", "at", "ts"))
        decision = _first(row, "decision", "action", "event")
        if moment is None or not isinstance(decision, str) or not decision.strip():
            skipped += 1
            continue
        task = _first(row, "task", "task_id", "id")
        reasons = row.get("reasons", row.get("reason", ()))
        if isinstance(reasons, str):
            reasons = (reasons,)
        if not isinstance(reasons, (list, tuple)):
            reasons = ()
        failure_class = _first(row, "class", "failure_class")
        lane = row.get("lane")
        result.append({
            "time": moment,
            "task": "" if task is None or isinstance(task, bool) else str(task).strip(),
            "lane": lane.strip() if isinstance(lane, str) else "",
            "decision": decision.strip().lower(),
            "reasons": tuple(str(reason) for reason in reasons),
            "class": failure_class if isinstance(failure_class, str) and failure_class else None,
            "label": str(row.get("label") or ""),
            "taken": row.get("taken") is not False,  # a shadow-mode release did not happen
        })
    result.sort(key=lambda row: row["time"])
    return result, skipped


def _from_row(row: Mapping[str, Any], state: str) -> TaskSummary:
    moment = row["time"] if state in ("done", "failed") else None
    return TaskSummary(
        id=row["task"] or "?",
        lane=row["lane"],
        state=state,
        label=row["label"],
        finished_at=moment,
        failure_class=row["class"] if state == "failed" else None,
        reasons=row["reasons"] if state == "held" else (),
    )


def _suggestion_text(item: Any) -> str:
    text = item if isinstance(item, str) else getattr(item, "message", None)
    return text.strip() if isinstance(text, str) else ""


def _first(row: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if row.get(key) is not None:
            return row[key]
    return None


def _state(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    value = _STATE_ALIASES.get(value, value)
    return value if value in TASK_STATES else None


def _moment(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    return None


def _require_aware(moment: Any, name: str) -> None:
    if not isinstance(moment, datetime) or moment.tzinfo is None:
        raise ValueError(f"{name} must be a datetime with a time zone")


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat(timespec="seconds")


def _short(text: str | None) -> str:
    if not text:
        return "?"
    moment = datetime.fromisoformat(text)
    return moment.strftime("%Y-%m-%d %H:%M") + (moment.strftime(" %z") if moment.utcoffset() else " UTC")


def _first_line(text: str | None) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
