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
  killed (D35). A run's files are read only inside its own time window, and retries that
  share a task folder are linked (D76).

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
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from trefoil import (confignotes, crewhooks, debt, diskwatch, entropy, failures, lookcheck, ownerwords, pausewatch, planner,
                     preflight, research, routing)
from trefoil.cards import done_paths
from trefoil.config import Config
from trefoil.effort import EffortChoice, EffortRules, effort_problems, lane_cap, load_rules, resolve_model
from trefoil.executors.pueue import DONE, PAUSED, QUEUED, RUNNING, STASHED, ExternalTask
from trefoil.governor import (
    FAILED,
    FINISHED,
    LOG_FILE,
    RELEASE,
    RUN,
    SHADOW,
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
from trefoil.governor import profile as profile_task
from trefoil.seats import AUTHORIZATION_LABEL
from trefoil.guards import GuardSet, HistoryEvent, load_guards
from trefoil.guards import evaluate as evaluate_guards
from trefoil.groupwatch import report_section as queue_groups_section
from trefoil.hardware.base import HardwareBackend
from trefoil.jobqueue import JobQueue
from trefoil.power import FullPower
from trefoil.quota import QuotaState, hold_until
from trefoil.report import Report, ReportSettings, TaskSummary, build_report
from trefoil.timeutil import Clock, from_iso, to_iso, utcnow

LISTING_LIMIT = 2000  # entries of a task folder listing handed to the guards
LISTING_DEPTH = 4
RECORD_FILES = MappingProxyType({"review": "REVIEW.json", "manifest": "MANIFEST.json"})  # guard records in a task folder
ALLOWED_WRITES_FILE = "ALLOWED_WRITES.txt"
LOG_READ_LIMIT = 8 * 1024 * 1024  # bytes of the decision log a report reads (the newest part)
STREAK_READ_LIMIT = 2 * 1024 * 1024  # bytes of the decision log read for the release-time effort streak
STREAK_GUARD = "effort-streak"
_READ_LIMIT = 256 * 1024
_SKIP_DIRS = {".git", ".trefoil", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
# Kinds that say something about the lane's work, so they count for routing. Quota,
# cancellation, a busy lock, a network blip, a content filter and a stated blocker (the
# brief lacks something) say nothing about it.
# A partial result is not one either: it is never counted as delivered, nor against the lane (D76).
ROUTED_KINDS = (failures.OK, "declined", "punted", "limit", "build-broken", "time-box", "unknown")
NEEDS_LEAD_FILE = "NEEDS_LEAD.md"
GOOD_ENDS = (failures.OK, "succeeded")  # how a later attempt that made an earlier one good is shown
_COPY_SUFFIX = re.compile(r"(?:-rq|-rr\d*)$")  # Trefoil's own copies of a task: re-queue after quota, reroute
_BLOCKED_LINE = re.compile(r"(?i)^\s*(?:\*\*)?blocked(?:\*\*)?\s*[:：(\-—]")
_VERBATIM_LINE = re.compile(r"(?i)^\s*owner['’]s request, verbatim\s*:")
_GOAL_HEADING = re.compile(r"(?im)^\s{0,3}##\s+goal\s*#*\s*$")
_TITLE = re.compile(r"(?m)^\s{0,3}#\s+(\S.*?)\s*#*\s*$")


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
    policy: routing.RoutingPolicy | None = None,
    log_path: Path | None = None,
) -> Callable[[ExternalTask, TaskProfile, GovernorSnapshot], list[Any]]:
    """A ``guard_eval`` for the governor: ``guards.evaluate`` over a ``GuardContext`` built
    from the task, plus

    - the owner's hard limits (D39): a card whose goal or brief matches a ``[policy]
      hard_limits`` pattern, or that a lane declined under a hard limit, is refused in
      every lane (``routing.blocking_limit``);
    - a stated effort (``EFFORT.txt`` or the card) above the owner's lane cap or the task
      type's ceiling, or one the lane does not accept, is refused: the launcher reads the
      stated tier, so it is never clamped behind its back (``effort.effort_problems``);
    - the lane's model check (``effort.resolve_model``).

    The context's ``now`` is the task's submission time, so a guard that counts
    cancellations (``restart-same-goal``) judges the task as it was submitted, and its
    verdict does not change from tick to tick, nor when the governor restarts: a finished
    task's effort and goal are read back from its folder. History holds one ``submit`` per
    earlier task of a governed group and one ``cancel`` per killed one.

    ``effort-streak`` follows ``[guards] effort_streak_at``: ``release`` (the default) judges
    the task now, against the governor's own releases in this mode (from its decision log at
    ``log_path``, plus the releases earlier in this pass), never the history of task folders;
    ``submit`` and ``off`` leave it out (the owner's submit tool enforces it, or nothing does)."""
    settings = settings or load_governor_settings(config)
    policy = policy if policy is not None else routing.load_policy(config)
    log_path = Path(log_path) if log_path is not None else config.state_dir / LOG_FILE
    streak_at = guard_set.settings.effort_streak_at
    known: dict[tuple[int, str], _Known] = {}
    seen_tasks: list[Any] = [None]  # the task list of the tick last remembered (one per tick)
    outcomes: list[tuple[routing.RouteOutcome, ...]] = [()]
    released: list[dict[str, HistoryEvent]] = [{}]  # task id -> its first release in this mode, for the streak
    seals: list[tuple[ownerwords.Seal, ...]] = [()]  # the owner's sealed words, read once per tick (D49)
    seal_problems: list[tuple[str, ...]] = [()]
    drift: list[Any] = [None, ""]  # the entropy gate (CREW.md section 5), read once per tick, and why it could not be
    look: list[Any] = [None, ""]  # the look gate (CREW.md section 6), the same way

    def remember(snapshot: GovernorSnapshot) -> None:
        """Keep what each governed task looked like, so its submission still counts after it finished."""
        if seen_tasks[0] is snapshot.tasks:
            return
        seen_tasks[0] = snapshot.tasks
        live = {(task.id, _stamp(task.created_at)) for task in snapshot.tasks}
        for key in [key for key in known if key not in live]:
            del known[key]
        for item in snapshot.tasks:
            other = snapshot.profiles.get(item.id)
            if other is not None and other.lane:
                known[(item.id, _stamp(item.created_at))] = _Known(
                    other.lane, other.effort or "", task_goal(item, other), _shown(config, other.folder))
        outcomes[0] = routing.load_history(config.state_dir).outcomes if policy.hard_limits else ()
        released[0] = _logged_releases(log_path, snapshot.mode) if streak_at == "release" else {}
        if settings.owner_words != "off" or settings.unset_holds:  # until sealed, every check asks (D74)
            seals[0], seal_problems[0] = ownerwords.load_seals(config.state_dir)
        try:
            drift[0], drift[1] = crewhooks.entropy_gate(config), ""
        except Exception as exc:  # noqa: BLE001 - a broken [entropy] table or ledger must not stop the governor
            drift[0], drift[1] = entropy.Gate(), f"{type(exc).__name__}: {exc}"
        try:
            look[0], look[1] = crewhooks.look_gate(config), ""
        except Exception as exc:  # noqa: BLE001 - nor must a broken [entropy.look] table or references ledger
            look[0], look[1] = None, f"{type(exc).__name__}: {exc}"

    def info(other: ExternalTask) -> _Known:
        """What an earlier task looked like; a task finished before this governor started is
        read from its folder once (its EFFORT.txt or card, its brief)."""
        key = (other.id, _stamp(other.created_at))
        if key not in known:
            lane = settings.groups[other.group]
            try:
                found = profile_task(other, config, settings)
                known[key] = _Known(lane, found.effort or "", task_goal(other, found), _shown(config, found.folder))
            except Exception:  # noqa: BLE001 - an unreadable folder: the submission still counts, without an effort
                known[key] = _Known(lane, "", other.label or "", "")
        return known[key]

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
            history=_history(task, snapshot, info, settings),
            records=MappingProxyType(_records(profile.folder)),
        )
        hits: list[Any] = []
        # the command line and the label count too: a task submitted as `agent -p "..."` has no brief file
        text = "\n".join([task_goal(task, profile), profile.brief, task.original_command or task.command, task.label or ""])
        blocked = routing.blocking_limit(text, policy, outcomes[0], card=card_id(config, task, profile))
        if blocked is not None:
            name, reason = blocked
            hits.append(("refuse", f"hard-limit [{name or 'owner limit'}]: {reason}; it is not released in any lane (D39)"))
        mode, why = ownerwords.until_sealed(settings.owner_words, "owner_words" in settings.unset_holds,
                                            profile.brief, profile.card, seals[0], "owner_words")
        hits.extend(owner_words_checks(profile, mode, seals[0], seal_problems[0], why))
        hits.extend(handoff_order_checks(task, profile, settings, seals[0]))
        hits.extend(entropy_checks(config, profile, drift[0], drift[1]))
        hits.extend(look_checks(profile, look[0], look[1]))
        for guard in guard_set.guards:
            if guard.name != STREAK_GUARD:
                hits.extend(evaluate_guards(ctx, [guard]))
            elif streak_at == "release":
                events = {**released[0], **_pass_releases(snapshot, released[0])}
                events.pop(str(task.id), None)  # its own earlier release, if it is a candidate again
                hits.extend(evaluate_guards(replace(ctx, now=snapshot.now, history=tuple(events.values())), [guard]))
        hits.extend(effort_checks(profile, rules, snapshot.now))
        hits.extend(model_checks(profile, rules, files))
        return hits

    return evaluate


def owner_words_checks(
    profile: TaskProfile,
    mode: str,
    seals: Sequence[ownerwords.Seal],
    problems: Sequence[str] = (),
    why: str = "",
) -> list[tuple[str, str]]:
    """The owner's words in the brief against the seals (D49), for every new release.
    ``hold`` (the default) holds a brief whose verbatim line was changed, names words the
    owner never sealed or lost its verbatim line; ``note`` only warns; ``off`` skips it.
    ``why`` says why a hold became a note (``ownerwords.until_sealed``, D74)."""
    if mode == "off" or not profile.brief:
        return []
    found = ownerwords.check(profile.brief, profile.card, seals)
    if not found.problem:
        return []
    where = f" (in {profile.brief_file})" if profile.brief_file else ""
    reason = f"owner-words [{found.status}]: {found.reason}{where}"
    if problems:
        reason += f"; seal store: {problems[0]}"
    if mode == "hold":
        return [("hold", f"{reason}; it is held until the brief carries the owner's words unchanged "
                         f"([governor] owner_words = \"hold\")")]
    return [("warn", f"{reason}; {why}" if why else reason)]


def handoff_order_checks(task: ExternalTask, profile: TaskProfile, settings: GovernorSettings,
                         seals: Sequence[ownerwords.Seal] = ()) -> list[tuple[str, str]]:
    """The layout of a brief that carries the owner's words, at every new release (D51): the
    owner's words come first, and right after them each ``[governor] analysis_from`` lane's
    ``## Analysis from <lane>`` section (its judgment, analysis and breakdown), so every lane
    that receives the brief starts from the same words and the same breakdown. A seat in
    ``analysis_exempt_seats`` (the commander, by default) writes that analysis, and a
    research task (``-rs``) only reads, so neither needs the sections yet."""
    mode = settings.handoff_order
    if mode == "off" or not profile.brief:
        return []
    analysts: Sequence[str] = settings.analysis_from
    if (profile.seat or "") in settings.analysis_exempt_seats or research.is_research_label(task.label):
        analysts = ()
    found = ownerwords.order(profile.brief, profile.card, analysts)
    if not found.problem:
        return []
    where = f" (in {profile.brief_file})" if profile.brief_file else ""
    reason = f"handoff-order [{found.status}]: {found.reason}{where}"
    mode, why = ownerwords.until_sealed(mode, "handoff_order" in settings.unset_holds, profile.brief, profile.card,
                                        seals, "handoff_order")
    if mode == "hold":
        return [("hold", f"{reason}; it is held until the brief is laid out that way ([governor] handoff_order = \"hold\")")]
    return [("warn", f"{reason}; {why}" if why else reason)]


def entropy_checks(config: Config, profile: TaskProfile, gate: entropy.Gate | None, problem: str = "") -> list[tuple[str, str]]:
    """How much of the owner's request the brief still carries (CREW.md section 5, D56), at
    every new release. A brief another lane marked as having lost the goal is held; a brief
    whose own wording carries almost none of the request is held once that threshold rests
    on production labels, and warned about before. ``[entropy] check``: hold | note | off."""
    if gate is None or not profile.brief:
        return []
    found = entropy.release_check(profile.brief, profile.card, profile.folder, profile.lane or "", gate,
                                  _shown(config, profile.folder) if profile.folder is not None else "")
    if found is None:
        return []
    if problem:
        return [(found[0], f"{found[1]}; [entropy] could not be read ({problem}), so its defaults were used")]
    return [found]


def look_checks(profile: TaskProfile, gate: lookcheck.LookGate | None, problem: str = "") -> list[tuple[str, str]]:
    """The look of the work against the references the owner sealed with his words (CREW.md
    section 6, D73), at every new release under that request. A look another lane scored under
    the line, or one that fell far from its best, holds the release and names what looks off;
    a look nobody compared for a while is said to be due. ``[entropy.look] check``: hold | note | off."""
    if gate is None:
        return [("warn", f"look check not read: [entropy.look] or its records could not be read ({problem})")] \
            if problem and ownerwords.quoted_request(profile.brief or "") else []
    found = lookcheck.release_check(profile.brief or "", gate)
    return [found] if found is not None else []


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
        "project_root": _absolute(config.root) if isinstance(allowed, list) else None,
        "done_paths": done_paths(card.get("done_when")) or None,
        "output_mb": _number(card.get("output_mb")),
        "resources": list(profile.resources),
        "same_effort_reason": _text(card.get("same_effort_reason")),
        "round": card.get("round") if isinstance(card.get("round"), int) and not isinstance(card.get("round"), bool) else None,
    }
    return {key: value for key, value in values.items() if value not in (None, "")}


def effort_checks(profile: TaskProfile, rules: EffortRules | None, now: datetime | None = None) -> list[tuple[str, str]]:
    """``refuse`` when a stated tier (``EFFORT.txt`` or the card's ``effort``) is above the
    owner's lane cap or the task type's ceiling, or not a tier the lane accepts. A planner
    tier is already inside them. The tier is not clamped: the task's launcher reads the
    stated tier, so the owner (or the commander) changes it."""
    if rules is None or not profile.lane or not profile.effort or profile.effort_source not in ("file", "card"):
        return []
    task_type = _text(profile.card.get("task_type")) or None
    where = "EFFORT.txt" if profile.effort_source == "file" else f"the effort in {profile.brief_file or 'the card'}"
    return [("refuse", f"effort-cap: {problem}; change {where}")
            for problem in effort_problems(profile.effort, task_type, rules.lane(profile.lane), rules, now)]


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
    """What the task is for, used to spot the same goal running twice: the card's ``goal``,
    else the first line under a ``## Goal`` heading (seat briefs), else the first ``# ``
    title, else the front matter's ``subject`` or ``brief`` id, else the first line of text
    that is not the owner's authorization or the verbatim request (lines many unrelated
    briefs share), else the task's label."""
    goal = _text(profile.card.get("goal"))
    if goal:
        return goal
    body = _FRONT_MATTER.sub("", profile.brief or "", count=1)
    heading = _GOAL_HEADING.search(body)
    if heading:
        for line in body[heading.end():].splitlines():
            if line.strip().startswith("#"):
                break
            if line.strip():
                return line.strip()[:200]
    title = _TITLE.search(body)
    if title:
        return title.group(1)[:200]
    for key in ("subject", "brief"):
        value = profile.card.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
            return str(value).strip()[:200]
    for line in body.splitlines():
        text = line.strip().lstrip("#").strip()
        if not text or text.startswith(AUTHORIZATION_LABEL) or _VERBATIM_LINE.match(text) or text.startswith("<!--"):
            continue
        return text[:200]
    return task.label or ""


def card_id(config: Config, task: ExternalTask, profile: TaskProfile) -> str:
    """The card a task carries, for routing: the task folder (stable across resubmissions),
    else the label, else the task id."""
    if profile.folder is not None:
        return _shown(config, profile.folder)
    return task.label or f"task-{task.id}"


REPORT_ONLY_FILES = ("PREFLIGHT.md", "DONE.txt", "EFFORT.txt", "EFFORT_REASON.txt", ownerwords.REQUEST_CHECK_FILE,
                     NEEDS_LEAD_FILE, entropy.CHECK_FILE, entropy.REQUEST_FILE, lookcheck.REQUEST_FILE)  # a seat may write these and still have done no work


def changed_files(folder: Path | None, since: float, settings: GovernorSettings, limit: int = LISTING_LIMIT) -> list[str]:
    """Files in the task folder changed at or after ``since`` (a timestamp), other than the
    answer files and the report-only files; at most ``limit`` are looked at. Without a folder
    nothing can be ruled out, so the folder's absence counts as one change."""
    if folder is None or not folder.is_dir():
        return ["(no task folder to check)"]
    skip = {*settings.answer_files, *REPORT_ONLY_FILES}
    found: list[str] = []
    seen = 0
    for path in sorted(folder.rglob("*")):
        seen += 1
        if seen > limit:
            found.append(f"(more than {limit} entries; not all checked)")
            break
        relative = path.relative_to(folder)
        if any(part in _SKIP_DIRS for part in relative.parts) or not path.is_file():
            continue
        if len(relative.parts) == 1 and relative.name in skip:
            continue
        try:
            if path.stat().st_mtime >= since:
                found.append(relative.as_posix())
        except OSError:
            continue
    return found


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
    known: Callable[[ExternalTask], _Known],
    settings: GovernorSettings,
) -> tuple[HistoryEvent, ...]:
    events: list[HistoryEvent] = []
    for other in snapshot.tasks:
        if other.id == task.id or other.created_at is None or not settings.groups.get(other.group):
            continue
        info = known(other)
        if task.created_at is None or (other.created_at, other.id) < (task.created_at, task.id):
            events.append(HistoryEvent("submit", other.created_at, goal=info.goal, folder=info.folder,
                                       lane=info.lane, effort=info.effort))
        if other.status == DONE and other.result == "Killed" and other.end is not None:
            events.append(HistoryEvent("cancel", other.end, goal=info.goal, folder=info.folder, lane=info.lane))
    return tuple(events)


def _logged_releases(log_path: Path, mode: str) -> dict[str, HistoryEvent]:
    """The governor's own releases in ``mode`` from the newest part of its decision log: one
    ``release`` event per task (its first), with its lane and effort. Run mode counts only the
    releases the queue took; a resume is not a new choice of effort and is left out."""
    found: dict[str, HistoryEvent] = {}
    for row in read_decision_log(log_path, STREAK_READ_LIMIT):
        if row.get("decision") != RELEASE or row.get("mode") != mode or row.get("status") == PAUSED:
            continue
        if mode == RUN and not row.get("taken"):
            continue
        key = str(row.get("task"))
        try:
            at = from_iso(str(row.get("at")))
        except ValueError:
            continue
        if key not in found:
            found[key] = HistoryEvent("release", at, lane=str(row.get("lane") or ""), effort=str(row.get("effort") or ""))
    return found


def _pass_releases(snapshot: GovernorSnapshot, logged: Mapping[str, HistoryEvent]) -> dict[str, HistoryEvent]:
    """Releases this pass made that the decision log does not hold yet (it is written after the tick)."""
    by_id = {task.id: task for task in snapshot.tasks}
    found: dict[str, HistoryEvent] = {}
    for task_id in snapshot.starting:
        task, profile = by_id.get(task_id), snapshot.profiles.get(task_id)
        if str(task_id) in logged or task is None or profile is None or task.status == PAUSED:
            continue
        found[str(task_id)] = HistoryEvent("release", snapshot.now, lane=profile.lane or "", effort=profile.effort or "")
    return found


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
) -> Callable[..., EffortChoice]:
    """An ``effort_tier`` for the governor: ``effort.tier`` through ``planner.plan``, so a lane
    low on quota lowers a non-critical tier by one and full power puts it at the lane's top
    allowed tier. Owner caps are never raised. Every choice carries its reasons (D37).
    ``priority`` (the queue's) and ``critical`` (the card's ``critical: true``) reach the
    planner, so ``[effort.planner] critical_priority`` keeps urgent work at its tier."""

    def choose(brief: str, task_type: str, lane: str, *, priority: int = 0, critical: bool = False) -> EffortChoice:
        now = clock()
        state = power.status(now) if power is not None else None
        job = planner.PlanJob(id="task", lane=lane, task_type=task_type or None,
                              brief=_FRONT_MATTER.sub("", brief or "", count=1), priority=priority, critical=critical)
        [chosen] = planner.plan([job], quota_states(), now, config, rules=rules, settings=settings, power=state)
        return EffortChoice(chosen.effort, chosen.reasons)

    return choose


def plan_order(
    config: Config,
    rules: EffortRules,
    settings: planner.PlannerSettings,
    power: FullPower | None,
    quota_states: Callable[[], Mapping[str, QuotaState]],
) -> Callable[[Sequence[ExternalTask], Mapping[int, TaskProfile], datetime], list[int]]:
    """The governor's candidate ``order``: one ``planner.plan`` over every candidate of the
    tick, so the queue is ordered by priority, then by quota pressure (a lane that has used
    less of its window goes first), then as given (REQUIREMENTS v1.1 item 2)."""

    def order(candidates: Sequence[ExternalTask], profiles: Mapping[int, TaskProfile], now: datetime) -> list[int]:
        state = power.status(now) if power is not None else None
        jobs = []
        for task in candidates:
            found = profiles.get(task.id)
            if found is None or not found.lane:
                continue
            jobs.append(planner.PlanJob(
                id=str(task.id), lane=found.lane, task_type=_text(found.card.get("task_type")) or None,
                brief=_FRONT_MATTER.sub("", found.brief or "", count=1), effort=found.effort,
                effort_reason=found.effort_source, priority=task.priority, critical=found.card.get("critical") is True,
                estimate_minutes=found.estimate_minutes,
            ))
        plans = planner.plan(jobs, quota_states(), now, config, rules=rules, settings=settings, power=state)
        return [int(item.job_id) for item in plans]

    return order


def model_describer(config: Config, rules: EffortRules) -> Callable[[str, str], str]:
    """The governor's ``model_for``: the model a tier becomes on a lane, said in one line."""

    def describe(lane: str, effort: str) -> str:
        choice = resolve_model(lane, effort, rules.lanes, rules.premium_models)
        configured = config.lane(lane).model if config.lane(lane) is not None else ""
        model = choice.model or configured or "the lane's own default"
        return f"{model} at {effort}" + (f" (premium, needs {choice.approval_file_needed})" if choice.premium else "")

    return describe


# -- finished tasks ----------------------------------------------------------------------


class FinishedTasks:
    """The governor's ``outcome_hook``: classify a finished task and apply its handling on
    the release side only.

    - ``quota``: hold the lane until the vendor reset (else window, cooldown or 15 min),
      counted from when the task ended, not from when the governor noticed;
    - ``declined`` / ``punted``: record the outcome for routing and suggest the next
      governed lane (``routing.next_lane``); a hard limit blocks the card in every lane;
    - ``limit``: a technical limit stated with evidence, recorded as ``limit`` for routing;
    - ``blocked``: the seat stopped at a stated blocker (an executor's preflight verdict
      ``blocked: ...``, or a ``NEEDS_LEAD.md`` that opens with ``blocked:``); it needs the
      commander and is not counted as a pass;
    - ``partial``: a done marker among the answer files opens with one of ``[governor]
      partial_markers``; never counted as delivered (nor recorded for routing), and tasks that
      wait for it stay held like those of an ``off-request`` result (D49, D76);
    - ``unknown``: count it; when it repeats, ``failures.propose_guard`` writes a draft rule;
    - every other class: a note saying what to do. The governor never restarts a task.

    In shadow mode nothing is written: no routing outcome and no proposal count (only the
    decision log row the governor writes itself).

    The final answer is read from ``[governor] answer_files`` in the task folder, only from
    files written inside the run's own window (``window``), and the log from the queue's
    ``log`` command. ``[governor] exit_codes`` maps a wrapper's exit codes to kinds. Retries
    of the same work in the same folder are named in the notes (``retry_notes``)."""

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
        self.tasks: Callable[[], Sequence[ExternalTask]] = lambda: ()  # the queue as the last tick read it
        self._folders: dict[tuple[int, str, str], str] = {}
        self._classes: dict[tuple[int, str], str] = {}  # (task id, end) -> the class this handler gave the run
        self._logged: dict[int, tuple[datetime, str]] | None = None  # outcome rows of the log, read once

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
        window = self.window(task, profile)
        parts = self.answer_parts(task, profile, window)
        answer = "\n\n".join(text for _, text in parts)
        lane = self.config.lane(profile.lane) if profile.lane else None
        failure = failures.classify(_exit(task), log_tail, answer,
                                    quota_patterns=lane.exhaustion_patterns if lane is not None else (),
                                    exit_codes=self.settings.reading.exit_codes)
        stated = routing.parse_decline(answer)  # the decline protocol line of seats/DECLINE.md
        if stated is not None and failure.kind in (failures.OK, "unknown", "declined", "punted", "limit"):
            failure = failures.FailureClass(
                "declined", f"DECLINED ({stated.decline_class or 'no class'}): {stated.reason}"[:240])
        elif failure.kind in (failures.OK, "unknown"):
            blocker = self.blocker(task, profile, window)
            partial = "" if blocker else self.partial(parts)
            if blocker:  # a stated blocker keeps its meaning, also when the done marker says partial
                failure = failures.FailureClass("blocked", blocker[:240])
            elif partial:
                failure = failures.FailureClass("partial", partial[:240])
        notes.extend(self.retry_notes(task, profile, failure.kind))
        return failure, answer, notes

    def window(self, task: ExternalTask, profile: TaskProfile) -> tuple[float | None, float | None]:
        """``(earliest, latest)`` modification time, in POSIX seconds, at which a file in the
        task folder counts for this run (``None``: no bound). It is the run's start minus
        ``[governor] answer_grace_seconds`` to its end plus the same, cut at the end of an
        earlier run and at the start of a later run of the same folder: a retry works in the
        folder of the run it retries, and its files are never that run's (D76)."""
        grace = self.settings.reading.grace_seconds
        low = task.start.timestamp() - grace if task.start is not None else None
        high = task.end.timestamp() + grace if task.end is not None else None
        for other in self.same_folder(task, profile):
            if task.start is not None and other.end is not None and other.end <= task.start:
                low = other.end.timestamp() if low is None else max(low, other.end.timestamp())
            if task.end is not None and other.start is not None and other.start >= task.end:
                high = other.start.timestamp() if high is None else min(high, other.start.timestamp())
        return low, high

    def blocker(self, task: ExternalTask, profile: TaskProfile,
                window: tuple[float | None, float | None] | None = None) -> str:
        """The blocker the seat stated in this run, else ``""``: an executor's preflight verdict
        ``blocked: ...``, or a ``NEEDS_LEAD.md`` whose first line says ``blocked``. Only files
        written inside the run's window count (``window``)."""
        if profile.folder is None:
            return ""
        window = window or self.window(task, profile)
        if profile.seat == "executor" and _written_in(profile.folder / preflight.PREFLIGHT_FILE, window):
            gate = preflight.check_folder(profile.seat, profile.folder)  # the window was checked just now
            if gate.held:
                return gate.detail
        path = profile.folder / NEEDS_LEAD_FILE
        if not _written_in(path, window):
            return ""
        first = next((line.strip() for line in (_read(path) or "").splitlines() if line.strip()), "")
        return f"{NEEDS_LEAD_FILE}: {first}" if _BLOCKED_LINE.match(first) else ""

    def answer_parts(self, task: ExternalTask, profile: TaskProfile,
                     window: tuple[float | None, float | None] | None = None) -> list[tuple[str, str]]:
        """``(file name, text)`` of each of ``[governor] answer_files`` written inside the run's
        window; a file from an earlier or a later run of the same folder is not this run's."""
        if profile.folder is None:
            return []
        window = window or self.window(task, profile)
        parts = []
        for name in self.settings.answer_files:
            path = profile.folder / name
            if not _written_in(path, window):
                continue
            text = _read(path)
            if text and text.strip():
                parts.append((name, text.strip()))
        return parts

    def answer(self, task: ExternalTask, profile: TaskProfile) -> str:
        return "\n\n".join(text for _, text in self.answer_parts(task, profile))

    def partial(self, parts: Sequence[tuple[str, str]]) -> str:
        """``"FILE: first line"`` when a done marker among the answer files opens with one of
        ``[governor] partial_markers``, else ``""``. ``NEEDS_LEAD.md`` is the blocker file, not a
        done marker: its ``blocked:`` line means ``blocked`` (``blocker``)."""
        for name, text in parts:
            if Path(name).name == NEEDS_LEAD_FILE:
                continue
            line = failures.partial_marker(text, self.settings.reading.partial_markers)
            if line:
                return f"{name}: {line}"
        return ""

    def same_folder(self, task: ExternalTask, profile: TaskProfile) -> list[ExternalTask]:
        """The other tasks of the queue (as the last tick read it) that work in this task's folder."""
        key = folder_key(profile.folder)
        if not key:
            return []
        return [other for other in self.tasks() if other.id != task.id and self.folder_of(other) == key]

    def folder_of(self, task: ExternalTask) -> str:
        cached = (task.id, task.original_command or task.command, task.path)
        if cached not in self._folders:
            if len(self._folders) > 20000:
                self._folders.clear()
            self._folders[cached] = folder_key(find_folder(task, self.settings.folder_pattern))
        return self._folders[cached]

    def attempts(self, task: ExternalTask, profile: TaskProfile) -> tuple[list[ExternalTask], list[ExternalTask]]:
        """The earlier and the later attempts of the same work: tasks of the same folder with
        the same label (Trefoil's ``-rq`` and ``-rr`` copy suffixes left out), by task id."""
        same = sorted((other for other in self.same_folder(task, profile) if same_work(task, other)),
                      key=lambda other: other.id)
        return [other for other in same if other.id < task.id], [other for other in same if other.id > task.id]

    def retry_notes(self, task: ExternalTask, profile: TaskProfile, kind: str) -> list[str]:
        before, after = self.attempts(task, profile)
        return retry_notes(kind, before, after, self.kind_of) if before or after else []

    def kind_of(self, task: ExternalTask) -> str:
        """What became of another attempt: the class this handler gave it, else the newest
        outcome row of the decision log written after it ended, else the queue's word."""
        known = self._classes.get((task.id, _stamp(task.end)))
        if known:
            return known
        if self._logged is None:
            self._logged = logged_classes(read_decision_log(self.config.state_dir / LOG_FILE))
        return attempt_kind(task, self._logged)

    def __call__(self, task: ExternalTask, profile: TaskProfile, mode: str, now: datetime) -> Outcome:
        failure, answer, notes = self.classify(task, profile)
        lane = profile.lane
        if failure is None:
            return Outcome(task.id, FAILED, lane, "dependency-failed", "none", "a task it waits for did not succeed",
                           notes=tuple(notes))
        handling = failure.handling
        outcome = Outcome(task.id, FINISHED if failure.kind == failures.OK else FAILED, lane, failure.kind,
                          handling.action, failure.evidence)
        passed = failure.kind == failures.OK
        if failure.kind == "partial":  # its dependents wait as for an off-request result (D49, D76)
            outcome = replace(outcome, off_request=f"the run says it is only partly done ({failure.evidence})"[:240])
        if passed:
            off = self.screen(task, profile, answer, notes)
            if off:
                outcome = replace(outcome, decision=FAILED, failure_class="off-request", handling="hold-dependents",
                                  evidence=off[:240], off_request=off[:240])
                notes.append("the result does not meet the owner's request, so tasks that wait for it stay held "
                             "until a reviewer's REQUEST_CHECK.md says \"Request check: met\"")
                passed = False
        category = _text(profile.card.get("category")) or _text(profile.card.get("task_type")) or "general"
        card = self.card_id(task, profile)
        shadow = mode == SHADOW
        if lane and failure.kind in ROUTED_KINDS and not shadow:
            try:
                ended, model = task.end or now, _text(profile.card.get("model"))
                routing.record_outcome(self.config.state_dir, routing.outcome_from_run(
                    lane, category, True, answer, at=ended, card=card, model=model) if passed else
                    routing.RouteOutcome(ended, lane, category, "failed", card, model, "", outcome.evidence)
                    if outcome.off_request else routing.outcome_from_run(
                    lane, category, False, answer, at=ended, card=card, model=model))
            except (OSError, ValueError) as exc:
                notes.append(f"cannot record the routing outcome: {exc}")
        elif lane and failure.kind in ROUTED_KINDS:
            notes.append("shadow mode: the outcome is not recorded for routing")
        kind = failure.kind
        if kind == "quota" and lane:
            ended = task.end or now
            until = quota_hold_until(self.config, lane, ended, failure.reset_hint)
            hint = f" (the lane said: {failure.reset_hint})" if failure.reset_hint else ""
            if until > now:
                notes.append(f"no new starts on lane {lane} until {to_iso(until)}{hint}")
                outcome = replace(outcome, hold_lane_until=until)
            else:  # noticed after the window it ran out in had already reset
                notes.append(f"lane {lane} ran out of quota at {to_iso(ended)}; its hold ended at {to_iso(until)}{hint}")
        elif kind in ("declined", "punted") or (kind == "limit" and "limit" in self.policy.reroute_on):
            if kind == "limit":
                notes.append(_NEXT_STEP["limit"])
            if lane:
                note, target = self.reroute(task, profile, category, card, kind=kind, answer=answer)
                notes.append(note)
                if target:
                    outcome = replace(outcome, reroute_lane=target)
        elif kind == "unknown" and shadow:
            notes.append("shadow mode: the unclassified failure is not counted for a guard proposal")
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
        if not shadow:  # the v1.2 records: versions, channel, scores, feedback, entropy (CREW.md)
            notes.extend(crewhooks.finished(self.config, task, profile, outcome, answer, now))
        if len(self._classes) > 20000:
            self._classes.clear()  # the decision log still has them
        self._classes[(task.id, _stamp(task.end))] = outcome.failure_class
        return replace(outcome, notes=tuple(notes))

    def screen(self, task: ExternalTask, profile: TaskProfile, answer: str, notes: list[str]) -> str:
        """Why a clean run's result does not meet the owner's request (D49), or ``""``.

        Only a brief that carries the owner's request is screened. A fresh
        ``REQUEST_CHECK.md`` (another seat's review) wins over the seat's own
        ``Request check:`` line. ``[governor] request_screen``: ``hold`` (the default) fails
        ``partly`` and ``not met``; ``strict`` also fails a result with no verdict; ``note``
        only notes the verdict; ``off`` skips it."""
        mode = self.settings.request_screen
        if mode == "off" or not profile.brief:
            return ""
        review = ""
        if profile.folder is not None:
            path = profile.folder / ownerwords.REQUEST_CHECK_FILE
            if _written_in(path, self.window(task, profile)):  # a later retry's review is not this run's
                review = _read(path) or ""
        found = ownerwords.screen(profile.brief, profile.card, answer, review)
        if found.verdict == "n/a":
            return ""
        why = ""
        if "request_screen" in self.settings.unset_holds:  # until sealed, a hold is a note (D74)
            mode, why = ownerwords.until_sealed(mode, True, profile.brief, profile.card,
                                                ownerwords.load_seals(self.config.state_dir)[0], "request_screen")
        said = f"Request check: {found.verdict}" + (f" ({found.reason})" if found.reason else "")
        if found.verdict == "met":
            notes.append(f"{said}, from {found.source}")
            return ""
        if found.verdict == "missing":
            if mode == "strict":
                return f"{found.reason} ([governor] request_screen = \"strict\")"
            notes.append(f"not screened against the owner's request: {found.reason}")
            return ""
        if mode == "note":
            notes.append(f"{said}, from {found.source}; " + (why or "not held ([governor] request_screen = \"note\")"))
            return ""
        return f"{said}, from {found.source}"

    def reroute(self, task: ExternalTask, profile: TaskProfile, category: str, card_id: str, *,
                kind: str = "declined", answer: str = "") -> tuple[str, str]:
        """``(note, lane)``. The candidates are the category's lanes and, with ``[routing]
        reroute_scope = "all"`` (the default), every other enabled lane a governed group runs,
        local models included (D51). With ``reroute = "suggest"`` a suggestion only: the owner
        or the commander sends the same brief, with the same hard limits, to the suggested
        lane, and ``lane`` is empty. With ``"copy"`` (the default, D50, D51) ``lane`` names the
        lane the governor adds one stashed copy for, when the card may be copied: a result
        in ``reroute_on``, not a ``rule-conflict`` decline (the brief needs the commander,
        not another lane), fewer than ``max_reroutes`` copies of the card so far, and a run
        that changed no file in the task folder (it declined before doing any work). The
        finished task and anything running are never touched; the copy waits stashed for
        the governor's admission checks, the owner's words included."""
        history = routing.load_history(self.config.state_dir)
        governed = set(self.settings.groups.values())  # a suggestion names a lane a governed group can run
        preferred = list(routing.candidates_for(category, self.policy, self.config))
        if self.policy.reroute_scope == "all":
            # every model that can take the card, local ones included: the category's lanes first, in their
            # order, then every other enabled lane a governed group runs (D51)
            preferred += [name for name, lane in self.config.lanes.items() if lane.enabled]
        candidates = tuple(lane for lane in dict.fromkeys(preferred)
                           if lane in governed and lane != profile.lane)  # the lane that just declined is not asked again
        text = "\n".join([task_goal(task, profile), profile.brief])
        decision = routing.next_lane(category, history, candidates, self.policy, card=card_id, text=text)
        if decision.refused or decision.lane is None:
            return f"not rerouted: {decision.reason}", ""
        suggestion = f"reroute suggestion: lane {decision.lane} ({decision.reason}); submit the same brief there"
        if self.policy.reroute != "copy":
            return suggestion, ""
        why_not = self.copy_blocker(task, profile, kind, answer)
        if why_not:
            return f"{suggestion}; not copied: {why_not}", ""
        return (f"reroute: lane {decision.lane} ({decision.reason}); one stashed copy of the same command and brief "
                f"goes to it ([routing] reroute = \"copy\")", decision.lane)

    def copy_blocker(self, task: ExternalTask, profile: TaskProfile, kind: str, answer: str) -> str:
        """Why a declined card is only suggested for another lane, not copied there; ``""`` when it may be."""
        if kind not in self.policy.reroute_on:
            return f"{kind} is not in [routing] reroute_on"
        stated = routing.parse_decline(answer)
        if stated is not None and stated.decline_class == "rule-conflict":
            return "the seat named a conflict between rules, which the commander settles in the brief"
        depth = routing.reroute_depth(task.label or "")
        if depth >= self.policy.max_reroutes:
            return f"the card was rerouted {depth} time{'s' if depth != 1 else ''} already ([routing] max_reroutes)"
        if not (task.command or task.original_command) or not task.path:
            return "the queue shows no command or working directory to copy"
        if task.start is None:
            return "the queue shows no start time, so work done in the run cannot be ruled out"
        changed = changed_files(profile.folder, task.start.timestamp(), self.settings)
        if changed:
            shown = ", ".join(changed[:3]) + (" ..." if len(changed) > 3 else "")
            return (f"the run changed {len(changed)} file{'s' if len(changed) != 1 else ''} in the task folder ({shown}), "
                    f"so a copy would start from half-done work; look first, then submit it by hand")
        return ""

    def card_id(self, task: ExternalTask, profile: TaskProfile) -> str:
        """The task folder (stable across resubmissions), else the label, else the task id."""
        return card_id(self.config, task, profile)


_NEXT_STEP = {
    "lock-timeout": "a lock was busy: submit it again later (the governor never restarts a task)",
    "build-broken": "the build is broken: tasks that wait for this one stay held until it succeeds",
    "transient": "a transient error: submit it again once; a second failure needs a look",
    "cancelled": "it was stopped by hand; nothing to do",
    "time-box": "the time box ran out: hand off what exists and decide the next round",
    "content-filter": "a content filter stopped it: reword the request before it runs again; it is not retried or rerouted as is",
    "limit": "the lane reported a technical limit with evidence: check it before the task runs again; routing does not "
             "ask this lane again for the same card",
    "blocked": "the seat stopped at a stated blocker: the commander answers with a new brief version or a written decision",
    "partial": "the run says it is only partly done: it is not counted as delivered, and tasks that wait for it stay "
               "held until a reviewer's REQUEST_CHECK.md says \"Request check: met\"; finish the rest in a new run",
}


# -- retries that share a task folder (D76) -----------------------------------------------------


def folder_key(folder: Path | None) -> str:
    """A task folder in a form two tasks can be compared by (absolute, case as the system folds it)."""
    return os.path.normcase(os.path.abspath(str(folder))) if folder is not None else ""


def same_work(first: ExternalTask, second: ExternalTask) -> bool:
    """Two tasks of one folder are attempts of the same work when their labels match, Trefoil's
    copy suffixes (``-rq``, ``-rr``, ``-rr2``) left out; a re-queue copy of an unlabelled task
    is labelled with that task's id."""
    one, two = _label_base(first.label), _label_base(second.label)
    return one == two or (not first.label and two == str(first.id)) or (not second.label and one == str(second.id))


def _label_base(label: str | None) -> str:
    text = (label or "").strip()
    while _COPY_SUFFIX.search(text):
        text = _COPY_SUFFIX.sub("", text)
    return text


def logged_classes(rows: Iterable[Mapping[str, Any]]) -> dict[int, tuple[datetime, str]]:
    """Task id -> ``(at, class)`` of the newest ``outcome`` row with a class, whichever mode wrote it."""
    found: dict[int, tuple[datetime, str]] = {}
    for row in rows:
        task, kind = row.get("task"), row.get("class")
        if row.get("event") != "outcome" or not isinstance(task, int) or isinstance(task, bool) or not kind:
            continue
        try:
            at = from_iso(str(row.get("at") or ""))
        except ValueError:
            continue
        if task not in found or at >= found[task][0]:
            found[task] = (at, str(kind))
    return found


def attempt_kind(task: ExternalTask, logged: Mapping[int, tuple[datetime, str]]) -> str:
    """The class of a finished attempt as the decision log has it (a row written after the run
    ended, so a reused id is not mistaken), else the queue's word: ``succeeded``, ``exit 20``,
    ``running``, ``queued``."""
    if task.status != DONE:
        return task.status.lower()
    row = logged.get(task.id)
    if row is not None and (task.end is None or row[0] >= task.end):
        return row[1]
    if task.succeeded:
        return "succeeded"
    if task.exit_code is not None:
        return f"exit {task.exit_code}"
    return (task.result or "done").lower()


def retry_notes(kind: str, before: Sequence[ExternalTask], after: Sequence[ExternalTask],
                kind_of: Callable[[ExternalTask], str], *, superseded: bool = True) -> list[str]:
    """``retry of task 13 (quota)`` and ``retried as task 14 (ok)``; with ``superseded``, a run
    that did not end ``ok`` and that a later attempt made good is said to be superseded."""
    notes = []
    if before:
        notes.append(f"retry of {_attempt_list(before, kind_of)}")
    if after:
        line = f"retried as {_attempt_list(after, kind_of)}"
        good = superseded_by(kind, after, kind_of)
        if superseded and good is not None:
            line += f"; superseded: task {good.id} made it good"
        notes.append(line)
    return notes


def superseded_by(kind: str, after: Sequence[ExternalTask], kind_of: Callable[[ExternalTask], str]) -> ExternalTask | None:
    """The first later attempt that ended well, for a run that did not."""
    if kind in GOOD_ENDS:
        return None
    return next((other for other in after if kind_of(other) in GOOD_ENDS), None)


def _attempt_list(tasks: Sequence[ExternalTask], kind_of: Callable[[ExternalTask], str]) -> str:
    items = [f"task {task.id} ({kind_of(task)})" for task in tasks]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def quota_hold_until(config: Config, lane_name: str, now: datetime, reset_hint: str = "") -> datetime:
    """Pass the time the run ended, even when observed later."""
    return hold_until(config.lane(lane_name), now, reset_hint)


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

    finished = FinishedTasks(config, client, settings, policy=policy, rules=rules)
    governor = Governor.from_config(
        config,
        client=client,
        backend=backend,
        clock=clock,
        guard_eval=guard_evaluator(config, guard_set, rules, settings, policy),
        settings=settings,
        holds=holds,
        outcome_hook=finished,
        hold_lane=queue.hold_lane,
        hold_deadlines=lambda: queue.holds() if config.db_path.exists() else {},
        record=record,
        model_for=model_describer(config, rules),
    )
    finished.tasks = lambda: governor.tasks  # retries of the same folder, for the window and the links (D76)
    governor.effort_tier = effort_chooser(config, rules, planner_settings, power,
                                          lambda: governor.quota_states(), clock)
    governor.order = plan_order(config, rules, planner_settings, power, lambda: governor.quota_states())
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


def task_summaries(tasks: Iterable[ExternalTask], settings: GovernorSettings,
                   logged: Mapping[int, tuple[datetime, str]] | None = None,
                   now: datetime | None = None) -> list[TaskSummary]:
    """The governed tasks of the external queue as the report sees them: running, paused,
    queued, stashed, scheduled (stashed with a delay that ends after ``now``: the queue
    enqueues it by itself), done or failed (a locked task counts as held). With ``logged`` (the
    newest outcome class per task, ``logged_classes``) a finished task is shown as the
    governor classified it: a clean exit whose result is ``partial``, ``off-request``,
    ``declined`` or ``blocked`` is failed, with that class."""
    states = {RUNNING: "running", QUEUED: "queued", STASHED: "stashed", PAUSED: "paused"}
    result = []
    for task in tasks:
        lane = settings.groups.get(task.group)
        if not lane:
            continue
        failure_class = None
        if task.status == DONE:
            state = "done" if task.succeeded else "failed"
            kind = attempt_kind(task, logged) if logged else ""
            if kind in failures.KINDS or kind == "off-request":
                state, failure_class = "failed", kind
        else:
            state = states.get(task.status, "held")
        later = task.enqueue_at if task.status == STASHED and now is not None and task.enqueue_at is not None \
            and task.enqueue_at > now else None
        if later is not None:
            state = "scheduled"
        result.append(TaskSummary(id=str(task.id), lane=lane, state=state, label=task.label or "",
                                  started_at=task.start, finished_at=task.end if task.status == DONE else None,
                                  failure_class=failure_class, scheduled_at=later))
    return result


def retry_links(tasks: Sequence[ExternalTask], settings: GovernorSettings,
                logged: Mapping[int, tuple[datetime, str]]) -> tuple[dict[str, str], dict[str, str]]:
    """For the report: ``(task id -> how it links to the other attempts of the same work,
    task id -> the later attempt that made a failed one good)``, over the governed tasks
    still in the queue that share a task folder and a label (D76)."""
    by_folder: dict[str, list[ExternalTask]] = {}
    for task in tasks:
        if settings.groups.get(task.group):
            key = folder_key(find_folder(task, settings.folder_pattern))
            if key:
                by_folder.setdefault(key, []).append(task)

    def kind_of(task: ExternalTask) -> str:
        return attempt_kind(task, logged)

    links: dict[str, str] = {}
    superseded: dict[str, str] = {}
    for group in by_folder.values():
        for task in group:
            same = sorted((other for other in group if other.id != task.id and same_work(task, other)),
                          key=lambda other: other.id)
            if not same:
                continue
            before = [other for other in same if other.id < task.id]
            after = [other for other in same if other.id > task.id]
            kind = kind_of(task)
            links[str(task.id)] = "; ".join(retry_notes(kind, before, after, kind_of, superseded=False))
            good = superseded_by(kind, after, kind_of) if task.status == DONE else None
            if good is not None:
                superseded[str(task.id)] = f"task {good.id} ({kind_of(good)})"
    return links, superseded


def paused_runs(rows: Sequence[Mapping[str, Any]], tasks: Sequence[ExternalTask], settings: GovernorSettings,
                now: datetime, since: datetime | None = None) -> list[dict[str, Any]]:
    """The pauses on record (``event: paused`` / ``resumed``) that reach into the report's
    window, each with the answer files its run wrote while it was paused: what they say may
    no longer hold. Reads file times only."""
    by_run: dict[tuple[int, str], list[pausewatch.Pause]] = {}
    for pause in pausewatch.episodes(rows):
        by_run.setdefault(pause.key, []).append(pause)
    live = {(task.id, _stamp(task.start)): task for task in tasks}
    found = []
    for key, pauses in by_run.items():
        task = live.get(key)
        folder = find_folder(task, settings.folder_pattern) if task is not None else None
        end = task.end if task is not None and task.status == DONE else None
        if task is not None and task.status == DONE and pauses[-1].resumed_at is None:
            pauses[-1] = replace(pauses[-1], resumed_at=max(end or now, pauses[-1].paused_at), seen=task.describe())
        stale = pausewatch.stale_files(pauses, folder, settings.answer_files, end=end, now=now)
        for pause in pauses:
            if since is not None and (pause.resumed_at or now) < since:
                continue
            files = [item for item in stale if item.pause is pause]
            found.append({**pause.to_dict(), "notes": [pause.describe(now)], "open": pause.resumed_at is None,
                          "stale": [item.to_dict() for item in files],
                          "line": f"{pause.task} [{pause.lane or '?'}]" + (f" {pause.label}" if pause.label else "")
                                  + f": {pause.describe(now)}" + "".join(f"; {item.describe()}" for item in files)})
    found.sort(key=lambda item: (item["paused_at"], item["task"]))
    return found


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
    debt_items: Sequence[debt.DebtItem] | None = None,
    pull_requests: Sequence[debt.PullRequest] = (),
    debt_notes: Sequence[str] = (),
    drives: Sequence[diskwatch.Drive] = (),
    groups: Mapping[str, Any] | None = None,
) -> Report:
    """``report.build_report`` over the governor's records, plus a "Disk" section (free space
    per drive in ``drives``, and the task folders that grew, from the ``event: disk`` rows)
    and a "Modes" section: full power, dated effort caps with their end, and lane holds.
    Finished tasks are shown with the class the governor gave them, retries of the same work
    are linked and a failure a later attempt made good is listed as superseded; a "Paused
    runs" section lists the pauses on record, with the answer files written while paused (D76).
    Pure apart from reading the full power state and, for a paused run, the times of its
    answer files. ``debt_items`` (``None``: the debt list is
    off) and ``pull_requests`` add an "Unreviewed" section: finished work nobody accepted
    (``trefoil.debt``). ``groups`` (the queue's group states, ``None`` when not read) adds a
    "Queue groups" section: paused governed groups and restart hazards (``trefoil.groupwatch``)."""
    settings = settings or load_governor_settings(config)
    report_settings = report_settings or ReportSettings()
    rules = rules or EffortRules()
    planner_settings = planner_settings or planner.PlannerSettings()
    rows = list(rows)
    quota = external_quota_states(config, tasks, settings.groups, now)
    waiting = [planner.PlanJob(id=str(task.id), lane=settings.groups[task.group]) for task in tasks
               if settings.groups.get(task.group) and task.status not in (RUNNING, DONE, PAUSED)
               and not (task.status == STASHED and task.enqueue_at is not None and task.enqueue_at > now)]
    suggestions = planner.suggestions(quota, waiting, now, planner_settings)
    logged = logged_classes(rows)
    links, superseded = retry_links(tasks, settings, logged)
    base = build_report(rows, task_summaries(tasks, settings, logged, now), quota, suggestions, now, since=since,
                        settings=report_settings, config=config, lanes=sorted(set(settings.groups.values())) or None,
                        retries=links, superseded=superseded)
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
    running = {task.id: to_iso(task.start) if task.start else "" for task in tasks if task.status == RUNNING}
    growers = diskwatch.growth(diskwatch.samples_from_rows(rows), running, now,
                               diskwatch.window_minutes(settings.disk.sample_minutes))
    lines = [base.markdown.rstrip("\n")]
    paused = paused_runs(rows, tasks, settings, now, since)
    if paused:
        lines += ["", f"## Paused runs ({len(paused)})", "",
                  *_capped_lines([f"- {item['line']}" for item in paused], report_settings.list_limit)]
    if debt_items is not None:
        lines += ["", *debt.render(debt_items, pull_requests, debt_notes, report_settings.list_limit)]
    disk_lines = diskwatch.render(drives, growers, settings.disk.warn_gb_per_hour)
    if disk_lines:
        lines += ["", *disk_lines]
    group_lines, group_data = queue_groups_section(tasks, groups, settings.groups, settings.groups_paused, config)
    if group_lines:
        lines += ["", *group_lines]
    lines += ["", "## Modes", "", *(f"- {item}" for item in modes)]
    if extra:
        lines += ["", "## Notes", "", *(f"- {item}" for item in extra)]
    data = dict(base.data)
    data["modes"] = modes
    if debt_items is not None:
        data["unreviewed"] = {"tasks": [item.to_dict() for item in debt_items],
                              "pull_requests": [pull.to_dict() for pull in pull_requests], "notes": list(debt_notes)}
    data["disk"] = {"drives": [drive.to_dict() for drive in drives], "growers": [item.to_dict() for item in growers]}
    data["paused"] = paused
    data["groups"] = group_data
    data["notes"] = list(data.get("notes", [])) + extra
    data["config_notes"] = list(confignotes.newest(rows))  # what the config last loaded had to say (D48); JSON only
    return Report("\n".join(lines) + "\n", MappingProxyType(data))


# -- small helpers -------------------------------------------------------------------------------


def _capped_lines(lines: list[str], limit: int) -> list[str]:
    if not limit or len(lines) <= limit:
        return lines
    return lines[:limit] + [f"- and {len(lines) - limit} more (every one is in the JSON report)"]


def _shown(config: Config, folder: Path | None) -> str:
    if folder is None:
        return ""
    try:
        return Path(folder).resolve().relative_to(config.root.resolve()).as_posix()
    except (ValueError, OSError):
        return Path(folder).as_posix()


def _absolute(path: Path) -> str:
    try:
        return Path(path).resolve().as_posix()
    except OSError:
        return Path(path).absolute().as_posix()


def _stamp(moment: datetime | None) -> str:
    return to_iso(moment) if moment is not None else ""


def _written_in(path: Path, window: tuple[float | None, float | None]) -> bool:
    """The file exists and was last written inside ``window`` (POSIX seconds; ``None``: no bound)."""
    try:
        written = path.stat().st_mtime
    except OSError:
        return False
    low, high = window
    return (low is None or written >= low) and (high is None or written <= high)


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
