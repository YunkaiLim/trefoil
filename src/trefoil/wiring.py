"""The v1.1 modules connected to the governor and to the owner's report.

``build_governor`` returns a ``Governor`` whose

- guard check is ``guards.evaluate`` over a context built from the task folder, its
  profile and the tick's snapshot (``guard_evaluator``), plus the lane's model check: a
  tier that becomes a premium model on the lane needs the lane's approval file;
- tier for a task without ``EFFORT.txt`` or a stated effort comes from ``effort.tier``
  through the planner, so low quota lowers it and full power raises it (``effort_chooser``).
  In run mode the governor writes that tier to ``EFFORT.txt`` before the release; in
  shadow mode it only reports it;
- quota holds are Trefoil's own lane holds (``JobQueue``);
- finished tasks are classified once with ``failures.classify`` (``FinishedTasks``). The
  handling stays on the release side: a run that ended out of quota holds its lane until
  the reset, a decline or punt is recorded for routing with a reroute suggestion, and an
  unknown failure that repeats writes a guard proposal. Nothing is restarted, paused or
  killed (D35).

``compose_report`` builds the owner's report from the decision log, the external queue
and the quota left, with the full power state, dated effort caps and lane holds.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

from trefoil import failures, planner, routing
from trefoil.config import Config
from trefoil.effort import EffortChoice, EffortRules, lane_cap, load_rules, resolve_model
from trefoil.executors.pueue import DONE, PAUSED, QUEUED, RUNNING, ExternalTask
from trefoil.governor import (
    FAILED,
    FINISHED,
    GovernorSettings,
    GovernorSnapshot,
    Governor,
    Outcome,
    TaskProfile,
    external_quota_states,
    find_folder,
    load_governor_settings,
    make_client,
)
from trefoil.guards import GuardSet, HistoryEvent, load_guards
from trefoil.hardware.base import HardwareBackend
from trefoil.jobqueue import JobQueue
from trefoil.power import FullPower
from trefoil.quota import QuotaState, window_bounds
from trefoil.report import Report, ReportSettings, TaskSummary, build_report
from trefoil.timeutil import Clock, to_iso, utcnow

LISTING_LIMIT = 2000  # entries of a task folder listing handed to the guards
LISTING_DEPTH = 4
RECORD_FILES = MappingProxyType({"review": "REVIEW.json", "manifest": "MANIFEST.json"})  # guard records in a task folder
ALLOWED_WRITES_FILE = "ALLOWED_WRITES.txt"
LOG_READ_LIMIT = 8 * 1024 * 1024  # bytes of the decision log a report reads (the newest part)
_READ_LIMIT = 256 * 1024
_SKIP_DIRS = {".git", ".trefoil", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
# Kinds that say something about the lane's work, so they count for routing. Quota,
# cancellation, a busy lock, a network blip and a content filter say nothing about it.
ROUTED_KINDS = (failures.OK, "declined", "punted", "build-broken", "time-box", "unknown")


# -- guards --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Known:
    """What the guard check remembers about a task after it has finished."""

    lane: str
    effort: str
    goal: str
    folder: str


def guard_evaluator(
    config: Config,
    guard_set: GuardSet,
    rules: EffortRules | None = None,
    settings: GovernorSettings | None = None,
) -> Callable[[ExternalTask, TaskProfile, GovernorSnapshot], list[Any]]:
    """A ``guard_eval`` for the governor: ``guards.evaluate`` over a ``GuardContext`` built
    from the task, plus the lane's model check (``effort.resolve_model``).

    The context's ``now`` is the task's submission time, so a guard that counts recent
    submissions (``effort-streak``) or cancellations (``restart-same-goal``) judges the
    task as it was submitted, and its verdict does not change from tick to tick.
    History holds one ``submit`` per earlier task of a governed group and one ``cancel``
    per killed one."""
    settings = settings or load_governor_settings(config)
    known: dict[tuple[int, str], _Known] = {}
    seen_snapshot: list[GovernorSnapshot | None] = [None]

    def remember(snapshot: GovernorSnapshot) -> None:
        """Keep what each governed task looked like, so its submission still counts after it finished."""
        if seen_snapshot[0] is snapshot:
            return
        seen_snapshot[0] = snapshot
        live = {(task.id, _stamp(task.created_at)) for task in snapshot.tasks}
        for key in [key for key in known if key not in live]:
            del known[key]
        for item in snapshot.tasks:
            other = snapshot.profiles.get(item.id)
            if other is not None and other.lane:
                known[(item.id, _stamp(item.created_at))] = _Known(
                    other.lane, other.effort or "", task_goal(item, other), _shown(config, other.folder))

    def evaluate(task: ExternalTask, profile: TaskProfile, snapshot: GovernorSnapshot) -> list[Any]:
        remember(snapshot)
        files = folder_listing(profile.folder) if profile.folder is not None else ()
        ctx = guard_set.context(
            task.created_at or snapshot.now,
            brief=profile.brief,
            folder=_shown(config, profile.folder),
            files=files,
            profile=MappingProxyType(guard_profile(config, task, profile, rules, files)),
            snapshot=MappingProxyType(_snapshot(config, snapshot)),
            history=_history(task, snapshot, known, settings, config),
            records=MappingProxyType(_records(profile.folder)),
        )
        hits: list[Any] = list(guard_set.evaluate(ctx))
        hits.extend(model_checks(profile, rules, files))
        return hits

    return evaluate


def guard_profile(
    config: Config,
    task: ExternalTask,
    profile: TaskProfile,
    rules: EffortRules | None = None,
    files: Sequence[str] = (),
) -> dict[str, Any]:
    """The ``profile`` mapping of a ``GuardContext`` (keys listed in ``docs/GUARDS.md``)."""
    card = profile.card
    quota = card.get("quota") if isinstance(card.get("quota"), Mapping) else {}
    model = _text(card.get("model"))
    if rules is not None and profile.lane and profile.effort:
        chosen = resolve_model(profile.lane, profile.effort, rules.lanes, rules.premium_models).model
        model = chosen or model
    if not model and profile.lane and config.lane(profile.lane) is not None:
        model = config.lane(profile.lane).model
    fallbacks = card.get("fallback_models")
    allowed = card.get("allowed_writes")
    if not isinstance(allowed, list) and profile.folder is not None and ALLOWED_WRITES_FILE in files:
        allowed = _lines(_read(profile.folder / ALLOWED_WRITES_FILE))
    values = {
        "id": str(task.id),
        "lane": profile.lane or "",
        "seat": profile.seat or "",
        "effort": profile.effort or "",
        "effort_source": profile.effort_source,
        "effort_reason": profile.effort_reason if profile.effort else "",
        "goal": task_goal(task, profile),
        "task_type": _text(card.get("task_type")),
        "category": _text(card.get("category")),
        "time_box_minutes": _number(card.get("time_box_minutes")),
        "max_minutes": _number(quota.get("max_minutes")),
        "model": model,
        "fallback_models": [str(item) for item in fallbacks] if isinstance(fallbacks, list) else None,
        "failover_from": _text(card.get("failover_from")),
        "allowed_writes": [str(item) for item in allowed] if isinstance(allowed, list) else None,
        "output_mb": _number(card.get("output_mb")),
        "resources": list(profile.resources),
        "same_effort_reason": _text(card.get("same_effort_reason")),
        "round": card.get("round") if isinstance(card.get("round"), int) and not isinstance(card.get("round"), bool) else None,
    }
    return {key: value for key, value in values.items() if value not in (None, "")}


def model_checks(profile: TaskProfile, rules: EffortRules | None, files: Sequence[str]) -> list[tuple[str, str]]:
    """``require:<file>`` when the task's tier becomes a premium model (or a premium tier) on
    its lane and the lane's approval file is not in the task folder."""
    if rules is None or not profile.lane or not profile.effort:
        return []
    choice = resolve_model(profile.lane, profile.effort, rules.lanes, rules.premium_models)
    needed = choice.approval_file_needed
    if not choice.premium or not needed or any(name.casefold() == needed.casefold() for name in files):
        return []
    return [(f"require:{needed}", f"lane-model [needs {needed} in the task folder]: {choice.reason}")]


def task_goal(task: ExternalTask, profile: TaskProfile) -> str:
    """The card's ``goal``, else the brief's first line of text, else the task's label."""
    goal = _text(profile.card.get("goal"))
    if goal:
        return goal
    body = _FRONT_MATTER.sub("", profile.brief or "", count=1)
    for line in body.splitlines():
        text = line.strip().lstrip("#").strip()
        if text:
            return text[:200]
    return task.label or ""


def folder_listing(folder: Path, limit: int = LISTING_LIMIT, depth: int = LISTING_DEPTH) -> tuple[str, ...]:
    """Files under ``folder`` as relative POSIX paths, bounded in count and depth; tool and
    state folders are skipped."""
    found: list[str] = []
    base = Path(folder)

    def walk(directory: Path, level: int) -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            return
        for entry in entries:
            if len(found) >= limit:
                return
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if level < depth and entry.name not in _SKIP_DIRS:
                    walk(Path(entry.path), level + 1)
            else:
                found.append(Path(entry.path).relative_to(base).as_posix())

    walk(base, 1)
    return tuple(found)


def _snapshot(config: Config, snapshot: GovernorSnapshot) -> dict[str, Any]:
    running = []
    by_id = {task.id: task for task in snapshot.tasks}
    for task_id in dict.fromkeys((*snapshot.running, *snapshot.starting)):
        task, profile = by_id.get(task_id), snapshot.profiles.get(task_id)
        if task is None or profile is None:
            continue
        running.append({"id": str(task_id), "goal": task_goal(task, profile), "folder": _shown(config, profile.folder),
                        "lane": profile.lane or ""})
    data: dict[str, Any] = {"running": running}
    if snapshot.hardware is not None and isinstance(snapshot.hardware.disk_free_mb, (int, float)):
        data["disk_free_mb"] = float(snapshot.hardware.disk_free_mb)
    return data


def _history(
    task: ExternalTask,
    snapshot: GovernorSnapshot,
    known: Mapping[tuple[int, str], _Known],
    settings: GovernorSettings,
    config: Config,
) -> tuple[HistoryEvent, ...]:
    events: list[HistoryEvent] = []
    for other in snapshot.tasks:
        if other.id == task.id or other.created_at is None or not settings.groups.get(other.group):
            continue
        info = known.get((other.id, _stamp(other.created_at)))
        if info is None:
            folder = find_folder(other, settings.folder_pattern)
            info = _Known(settings.groups[other.group], "", other.label or "", _shown(config, folder))
        if task.created_at is None or (other.created_at, other.id) < (task.created_at, task.id):
            events.append(HistoryEvent("submit", other.created_at, goal=info.goal, folder=info.folder,
                                       lane=info.lane, effort=info.effort))
        if other.status == DONE and other.result == "Killed" and other.end is not None:
            events.append(HistoryEvent("cancel", other.end, goal=info.goal, folder=info.folder, lane=info.lane))
    return tuple(events)


def _records(folder: Path | None) -> dict[str, Any]:
    records: dict[str, Any] = {}
    if folder is None:
        return records
    for key, name in RECORD_FILES.items():
        text = _read(folder / name)
        if text is None:
            continue
        try:
            records[key] = json.loads(text)
        except ValueError:
            continue  # an unreadable record is not evidence either way
    return records


# -- effort ----------------------------------------------------------------------------


def effort_chooser(
    config: Config,
    rules: EffortRules,
    settings: planner.PlannerSettings,
    power: FullPower | None,
    quota_states: Callable[[], Mapping[str, QuotaState]],
    clock: Clock = utcnow,
) -> Callable[[str, str, str], EffortChoice]:
    """An ``effort_tier`` for the governor: ``effort.tier`` through ``planner.plan``, so a lane
    low on quota lowers a non-critical tier by one and full power puts it at the lane's top
    allowed tier. Owner caps are never raised. Every choice carries its reasons (D37)."""

    def choose(brief: str, task_type: str, lane: str) -> EffortChoice:
        now = clock()
        state = power.status(now) if power is not None else None
        job = planner.PlanJob(id="task", lane=lane, task_type=task_type or None,
                              brief=_FRONT_MATTER.sub("", brief or "", count=1))
        [chosen] = planner.plan([job], quota_states(), now, config, rules=rules, settings=settings, power=state)
        return EffortChoice(chosen.effort, chosen.reasons)

    return choose


# -- finished tasks ----------------------------------------------------------------------


class FinishedTasks:
    """The governor's ``outcome_hook``: classify a finished task and apply its handling on
    the release side only.

    - ``quota``: hold the lane until its window resets (or its cooldown, else 15 min);
    - ``declined`` / ``punted``: record the outcome for routing and suggest the next lane
      (``routing.next_lane``); a hard limit blocks the card in every lane;
    - ``unknown``: count it; when it repeats, ``failures.propose_guard`` writes a draft rule;
    - every other class: a note saying what to do. The governor never restarts a task.

    The final answer is read from ``[governor] answer_files`` in the task folder (files
    older than the run are ignored) and the log from the queue's ``log`` command."""

    def __init__(
        self,
        config: Config,
        client: Any,
        settings: GovernorSettings | None = None,
        *,
        policy: routing.RoutingPolicy | None = None,
        rules: EffortRules | None = None,
    ):
        self.config = config
        self.client = client
        self.settings = settings or load_governor_settings(config)
        self.policy = policy if policy is not None else routing.load_policy(config)
        self.rules = rules

    def classify(self, task: ExternalTask, profile: TaskProfile) -> tuple[failures.FailureClass | None, str, list[str]]:
        """``(class, final answer, notes)``; the class is ``None`` for a task that never ran
        (a dependency failed). Reads the task folder and the queue log; writes nothing."""
        notes: list[str] = []
        if task.result == "DependencyFailed":
            return None, "", notes
        log_tail = ""
        if self.settings.log_lines > 0 and callable(getattr(self.client, "log", None)):
            try:
                log_tail = self.client.log(task.id, self.settings.log_lines)
            except Exception as exc:  # the answer files may still tell
                notes.append(f"cannot read the queue log of task {task.id}: {exc}")
        answer = self.answer(task, profile)
        lane = self.config.lane(profile.lane) if profile.lane else None
        failure = failures.classify(_exit(task), log_tail, answer,
                                    quota_patterns=lane.exhaustion_patterns if lane is not None else ())
        stated = routing.parse_decline(answer)  # the decline protocol line of seats/DECLINE.md
        if stated is not None and failure.kind in (failures.OK, "unknown", "declined", "punted"):
            failure = failures.FailureClass(
                "declined", f"DECLINED ({stated.decline_class or 'no class'}): {stated.reason}"[:240])
        return failure, answer, notes

    def answer(self, task: ExternalTask, profile: TaskProfile) -> str:
        if profile.folder is None:
            return ""
        parts = []
        for name in self.settings.answer_files:
            path = profile.folder / name
            try:
                if task.start is not None and path.stat().st_mtime < task.start.timestamp():
                    continue  # left over from an earlier run
            except OSError:
                continue
            text = _read(path)
            if text:
                parts.append(text.strip())
        return "\n\n".join(parts)

    def __call__(self, task: ExternalTask, profile: TaskProfile, mode: str, now: datetime) -> Outcome:
        failure, answer, notes = self.classify(task, profile)
        lane = profile.lane
        if failure is None:
            return Outcome(task.id, FAILED, lane, "dependency-failed", "none", "a task it waits for did not succeed",
                           notes=tuple(notes))
        handling = failure.handling
        outcome = Outcome(task.id, FINISHED if failure.kind == failures.OK else FAILED, lane, failure.kind,
                          handling.action, failure.evidence)
        category = _text(profile.card.get("category")) or _text(profile.card.get("task_type")) or "general"
        card_id = self.card_id(task, profile)
        if lane and failure.kind in ROUTED_KINDS:
            try:
                routing.record_outcome(self.config.state_dir, routing.outcome_from_run(
                    lane, category, failure.kind == failures.OK, answer, at=task.end or now, card=card_id,
                    model=_text(profile.card.get("model"))))
            except (OSError, ValueError) as exc:
                notes.append(f"cannot record the routing outcome: {exc}")
        kind = failure.kind
        if kind == "quota" and lane:
            until = quota_hold_until(self.config, lane, now)
            hint = f" (the lane said: {failure.reset_hint})" if failure.reset_hint else ""
            notes.append(f"no new starts on lane {lane} until {to_iso(until)}{hint}")
            outcome = replace(outcome, hold_lane_until=until)
        elif kind in ("declined", "punted") and lane:
            notes.append(self.reroute(task, profile, category, card_id))
        elif kind == "unknown":
            try:
                path = failures.propose_guard("unknown", failure.evidence, self.config.state_dir, now=now)
            except OSError as exc:
                notes.append(f"cannot count the unknown failure: {exc}")
            else:
                notes.append(f"guard proposal {path.stem} is waiting: trefoil guards accept {path.stem}" if path
                             else "unclassified failure counted; a guard proposal is written when it repeats")
        elif kind != failures.OK:
            notes.append(_NEXT_STEP.get(kind, handling.note))
        return replace(outcome, notes=tuple(notes))

    def reroute(self, task: ExternalTask, profile: TaskProfile, category: str, card_id: str) -> str:
        """A suggestion, never an automatic resubmission: the owner or the commander sends
        the same brief, with the same hard limits, to the suggested lane."""
        history = routing.load_history(self.config.state_dir)
        candidates = routing.candidates_for(category, self.policy, self.config)
        text = "\n".join([task_goal(task, profile), profile.brief])
        decision = routing.next_lane(category, history, candidates, self.policy, card=card_id, text=text)
        if decision.refused:
            return f"not rerouted: {decision.reason}"
        if decision.lane is None:
            return f"not rerouted: {decision.reason}"
        return f"reroute suggestion: lane {decision.lane} ({decision.reason}); submit the same brief there"

    def card_id(self, task: ExternalTask, profile: TaskProfile) -> str:
        """The task folder (stable across resubmissions), else the label, else the task id."""
        if profile.folder is not None:
            return _shown(self.config, profile.folder)
        return task.label or f"task-{task.id}"


_NEXT_STEP = {
    "lock-timeout": "a lock was busy: submit it again later (the governor never restarts a task)",
    "build-broken": "the build is broken: tasks that wait for this one stay held until it succeeds",
    "transient": "a transient error: submit it again once; a second failure needs a look",
    "cancelled": "it was stopped by hand; nothing to do",
    "time-box": "the time box ran out: hand off what exists and decide the next round",
    "content-filter": "a content filter stopped it: reword the request before it runs again; it is not retried or rerouted as is",
}


def quota_hold_until(config: Config, lane_name: str, now: datetime) -> datetime:
    """When a lane that ran out of quota may start work again: the end of its quota window,
    else its ``cooldown_minutes``, else 15 minutes (the same rule as the built-in worker)."""
    lane = config.lane(lane_name)
    if lane is not None and lane.quota is not None and lane.cooldown_minutes is None:
        return window_bounds(lane.quota, now)[1]
    minutes = lane.cooldown_minutes if lane is not None and lane.cooldown_minutes else 15
    return now + timedelta(minutes=minutes)


def _exit(task: ExternalTask) -> failures.ExitResult:
    if task.result == "Killed":
        return failures.ExitResult(cancelled=True)
    if task.result == "Success":
        return failures.ExitResult(code=task.exit_code if task.exit_code is not None else 0)
    if task.result == "Failed":
        return failures.ExitResult(code=task.exit_code)
    return failures.ExitResult(code=task.exit_code, error=task.detail or task.result or "")


# -- the whole governor ----------------------------------------------------------------------


def build_governor(
    config: Config,
    *,
    client: Any = None,
    backend: HardwareBackend | None = None,
    clock: Clock = utcnow,
    queue: JobQueue | None = None,
    run: Callable[..., Any] = subprocess.run,
    record: bool = True,
) -> Governor:
    """A governor with every v1.1 module wired in, from ``trefoil.toml``. ``record=False``
    builds one that writes nothing (no decision log, no outcomes, no holds), for ``explain``.
    Raises ``ConfigError`` / ``GuardError`` listing every problem in the tables it reads."""
    settings = load_governor_settings(config)
    guard_set = load_guards(config.root, config)
    rules = load_rules(config.root)
    planner_settings = planner.load_settings(config.root)
    policy = routing.load_policy(config)
    power = FullPower(config.state_dir, rules, clock)
    queue = queue or JobQueue(config.db_path, clock=clock)
    client = client or make_client(config, settings, run)

    def holds(lane: str, now: datetime) -> str | None:
        if not config.db_path.exists():
            return None
        until = queue.holds().get(lane)
        if until is None or until <= now:
            return None
        return f"lane {lane} is out of quota until {until:%Y-%m-%d %H:%M} UTC"

    governor = Governor.from_config(
        config,
        client=client,
        backend=backend,
        clock=clock,
        guard_eval=guard_evaluator(config, guard_set, rules, settings),
        settings=settings,
        holds=holds,
        outcome_hook=FinishedTasks(config, client, settings, policy=policy, rules=rules),
        hold_lane=queue.hold_lane,
        record=record,
    )
    governor.effort_tier = effort_chooser(config, rules, planner_settings, power,
                                          lambda: governor.quota_states(), clock)
    return governor


# -- the owner's report ------------------------------------------------------------------------


def read_decision_log(path: Path, limit: int = LOG_READ_LIMIT) -> list[dict[str, Any]]:
    """The JSON records of a decision log, newest part only when it is large. Unreadable
    lines are skipped (the report counts rows it cannot read)."""
    path = Path(path)
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            if size > limit:
                stream.seek(size - limit)
                stream.readline()  # drop the partial first line
            raw = stream.read()
    except OSError:
        return []
    rows = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def task_summaries(tasks: Iterable[ExternalTask], settings: GovernorSettings) -> list[TaskSummary]:
    """The governed tasks of the external queue as the report sees them."""
    states = {RUNNING: "running", QUEUED: "queued"}
    result = []
    for task in tasks:
        lane = settings.groups.get(task.group)
        if not lane:
            continue
        if task.status == DONE:
            state = "done" if task.succeeded else "failed"
        else:
            state = states.get(task.status, "held")
        result.append(TaskSummary(id=str(task.id), lane=lane, state=state, label=task.label or "",
                                  started_at=task.start, finished_at=task.end if task.status == DONE else None))
    return result


def compose_report(
    config: Config,
    rows: Iterable[Mapping[str, Any]],
    tasks: Sequence[ExternalTask],
    now: datetime,
    *,
    since: datetime | None = None,
    settings: GovernorSettings | None = None,
    report_settings: ReportSettings | None = None,
    rules: EffortRules | None = None,
    planner_settings: planner.PlannerSettings | None = None,
    power: FullPower | None = None,
    lane_holds: Mapping[str, datetime] | None = None,
    notes: Iterable[str] = (),
) -> Report:
    """``report.build_report`` over the governor's records, plus a "Modes" section: full
    power, dated effort caps with their end, and lane holds. Pure apart from reading the
    full power state."""
    settings = settings or load_governor_settings(config)
    report_settings = report_settings or ReportSettings()
    rules = rules or EffortRules()
    planner_settings = planner_settings or planner.PlannerSettings()
    quota = external_quota_states(config, tasks, settings.groups, now)
    waiting = [planner.PlanJob(id=str(task.id), lane=settings.groups[task.group]) for task in tasks
               if settings.groups.get(task.group) and task.status not in (RUNNING, DONE, PAUSED)]
    suggestions = planner.suggestions(quota, waiting, now, planner_settings)
    base = build_report(rows, task_summaries(tasks, settings), quota, suggestions, now, since=since,
                        settings=report_settings, config=config, lanes=sorted(set(settings.groups.values())) or None)
    modes: list[str] = []
    state = power.status(now) if power is not None else None
    modes.append(state.describe() if state is not None else "full power is off")
    for name in sorted(rules.lanes):
        cap = lane_cap(rules.lanes[name], now)
        if cap is not None and rules.lanes[name].max_effort_until is not None:
            modes.append(cap[1])
    for lane, until in sorted((lane_holds or {}).items()):
        if until > now:
            modes.append(f"lane {lane} holds new starts until {to_iso(until)}")
    extra = [note for note in notes if note]
    lines = [base.markdown.rstrip("\n"), "", "## Modes", "", *(f"- {item}" for item in modes)]
    if extra:
        lines += ["", "## Notes", "", *(f"- {item}" for item in extra)]
    data = dict(base.data)
    data["modes"] = modes
    data["notes"] = list(data.get("notes", [])) + extra
    return Report("\n".join(lines) + "\n", MappingProxyType(data))


# -- small helpers -------------------------------------------------------------------------------


def _shown(config: Config, folder: Path | None) -> str:
    if folder is None:
        return ""
    try:
        return Path(folder).resolve().relative_to(config.root.resolve()).as_posix()
    except (ValueError, OSError):
        return Path(folder).as_posix()


def _stamp(moment: datetime | None) -> str:
    return to_iso(moment) if moment is not None else ""


def _read(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(_READ_LIMIT)
    except OSError:
        return None
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return raw.decode(encoding, errors="replace")


def _lines(text: str | None) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip() and not line.strip().startswith("#")]


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None
