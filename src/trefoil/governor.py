"""Governor mode: decide when tasks of an external queue may start, and release them.

The external queue (pueue) owns task state and processes. Trefoil owns admission
decisions and their reasons (D33). The governor only ever releases work: it enqueues
a stashed task, starts or resumes one by id, stashes a queued task it holds, and sets
a governed group's parallel limit. It never pauses, kills or signals a task (D35).

One ``Governor.tick`` reads the queue, the hardware (with an averaged CPU), the lock
files and the quota holds, then walks the candidates (stashed, queued, or paused on
the governor's behalf) by priority and id, and releases at most one task per lane.
``shadow`` mode computes and logs the same decisions without calling any release
command. Every decision goes to ``<state_dir>/governor.jsonl``.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

import yaml

from trefoil.cards import EFFORTS, SEATS, Quota, parse_resource
from trefoil.config import STATE_DIR, Config, ConfigError, load_extension_table
from trefoil.executors.pueue import DONE, PAUSED, QUEUED, RUNNING, STASHED, ExternalTask, GroupState, PueueClient
from trefoil.hardware.averager import CpuAverager
from trefoil.hardware.base import HardwareBackend, HardwareReading
from trefoil.hardware.system import SystemBackend
from trefoil.locks import LockSpec, LockState, PidAlive, load_lock_specs, read_locks
from trefoil.quota import QuotaState, estimate_minutes, overlap_minutes, window_bounds
from trefoil.resources import Demands, ResourceSettings, check, load_resource_settings, parse_resources
from trefoil.scheduler import JobView, cap_reasons
from trefoil.timeutil import Clock, to_iso, utcnow

SHADOW = "shadow"
RUN = "run"
MODES = (SHADOW, RUN)
RELEASE = "release"
HOLD = "hold"
SKIP = "skip"
DEFAULT_FOLDER_PATTERN = r"--task-dir (\S+)"
DEFAULT_BRIEF_FILES = ("TASK.md", "BRIEF.md", "CARD.md")
DEFAULT_WARMUP_SECONDS = 60.0
LOG_FILE = "governor.jsonl"
SEEN_FILE = "governor_seen.json"  # finished tasks whose outcome was already handled
EFFORT_FILE = "EFFORT.txt"
EFFORT_REASON_FILE = "EFFORT_REASON.txt"
RESOURCES_FILE = "RESOURCES.txt"
DEFAULT_ANSWER_FILES = ("REPORT.md", "NEEDS_LEAD.md")
DEFAULT_LOG_LINES = 200
FINISHED = "finished"
FAILED = "failed"
_RELEASE_VIA = {STASHED: "enqueue", QUEUED: "start", PAUSED: "start"}
_READ_LIMIT = 256 * 1024  # bytes read from any one file in a task folder
_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)

HoldsProvider = Callable[[str, datetime], "str | None"]  # (lane, now) -> why the lane is held, or None
# (brief, task_type, lane) -> (effort, reasons), or an object with .effort and .reasons (effort.EffortChoice)
EffortTier = Callable[[str, str, str], Any]


# -- settings --------------------------------------------------------------------


@dataclass(frozen=True)
class InferRule:
    """Adds resources and tags to a task whose brief (or command) matches ``pattern``."""

    pattern: str
    resources: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    name: str = ""

    def matches(self, text: str) -> bool:
        return re.search(self.pattern, text) is not None


@dataclass(frozen=True)
class GovernorSettings:
    """The ``[governor]`` table."""

    groups: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))  # external group -> lane
    folder_pattern: str = DEFAULT_FOLDER_PATTERN  # regex over the command; group 1 is the task folder
    brief_files: tuple[str, ...] = DEFAULT_BRIEF_FILES  # the first one found in the folder is the brief
    infer: tuple[InferRule, ...] = ()
    warmup_seconds: float = DEFAULT_WARMUP_SECONDS  # a task started this recently is still "warming"
    stash_held_queued: bool = True  # in run mode, stash a queued task the governor holds
    paused_by_governor: frozenset[int] = frozenset()  # paused tasks the governor may resume
    seats: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))  # lane -> seat, from [seats]
    pueue_exe: str = "pueue"
    pueue_config: str = ""  # PUEUE_CONFIG_PATH for every call, relative to the project root; empty: pueue's default
    write_effort: bool = True  # run mode: write the planner's tier to EFFORT.txt before a release
    answer_files: tuple[str, ...] = DEFAULT_ANSWER_FILES  # where a finished task's final answer is read
    log_lines: int = DEFAULT_LOG_LINES  # lines of a finished task's queue log read to classify it (0 = none)


def governor_settings_from_table(
    table: Mapping[str, Any], config: Config, seats_table: Mapping[str, Any] | None = None
) -> GovernorSettings:
    """Read and validate ``[governor]``::

        [governor]
        pueue_exe = "pueue"
        pueue_config = ""          # the daemon's config file, if not pueue's default
        warmup_seconds = 60
        folder_pattern = '--task-dir (\\S+)'
        brief_files = ["TASK.md"]
        stash_held_queued = true
        paused_by_governor = []
        write_effort = true        # run mode writes the planner's tier to EFFORT.txt before a release
        answer_files = ["REPORT.md", "NEEDS_LEAD.md"]   # a finished task's final answer
        log_lines = 200            # lines of a finished task's queue log read to classify it

        [governor.groups]          # external group -> Trefoil lane
        agents = "codex"

        [[governor.infer]]
        pattern = "(?i)engine lock"
        resources = ["slot:engine", "lock:engine"]
        tags = ["engine"]

    ``seats_table`` is the ``[seats]`` table: entries ``seat = "lane"`` or ``seat = {lane = "..."}``
    give a task without a declared seat the seat of its lane. Raises ``ConfigError`` listing
    every problem."""
    if not isinstance(table, Mapping):
        raise ConfigError(["[governor] must be a table"])
    problems: list[str] = []
    known = {"groups", "folder_pattern", "brief_files", "infer", "warmup_seconds", "stash_held_queued", "paused_by_governor",
             "pueue_exe", "pueue_config", "write_effort", "answer_files", "log_lines"}
    for key in table:
        if key not in known:
            problems.append(f"[governor] unknown key {key!r}")

    groups: dict[str, str] = {}
    raw_groups = table.get("groups", {})
    if not isinstance(raw_groups, Mapping):
        problems.append("[governor.groups] must be a table of group = lane")
        raw_groups = {}
    for group, lane in raw_groups.items():
        if not isinstance(lane, str) or not lane.strip():
            problems.append(f"[governor.groups] {group} must name a lane")
        elif config.lane(lane.strip()) is None:
            problems.append(f"[governor.groups] {group} names an unknown lane {lane!r}")
        else:
            groups[str(group)] = lane.strip()

    pattern = table.get("folder_pattern", DEFAULT_FOLDER_PATTERN)
    if not isinstance(pattern, str) or not pattern:
        problems.append("[governor] folder_pattern must be a regular expression")
        pattern = DEFAULT_FOLDER_PATTERN
    else:
        try:
            if re.compile(pattern).groups < 1:
                problems.append("[governor] folder_pattern needs one capture group for the folder")
        except re.error as exc:
            problems.append(f"[governor] folder_pattern is not a valid regular expression: {exc}")

    brief_files = table.get("brief_files", list(DEFAULT_BRIEF_FILES))
    if not isinstance(brief_files, list) or not all(_plain_relative(item) for item in brief_files):
        problems.append("[governor] brief_files must be a list of file names inside the task folder")
        brief_files = list(DEFAULT_BRIEF_FILES)

    warmup = table.get("warmup_seconds", DEFAULT_WARMUP_SECONDS)
    if not _is_number(warmup) or not math.isfinite(warmup) or warmup < 0:
        problems.append("[governor] warmup_seconds must be a number of 0 or more")
        warmup = DEFAULT_WARMUP_SECONDS

    stash = table.get("stash_held_queued", True)
    if not isinstance(stash, bool):
        problems.append("[governor] stash_held_queued must be true or false")
        stash = True

    paused = table.get("paused_by_governor", [])
    if not isinstance(paused, list) or not all(_is_int(item) and item >= 0 for item in paused):
        problems.append("[governor] paused_by_governor must be a list of task ids")
        paused = []

    rules = _infer_rules(table.get("infer", []), problems)

    exe = table.get("pueue_exe", "pueue")
    if not isinstance(exe, str) or not exe.strip():
        problems.append("[governor] pueue_exe must name the pueue executable")
        exe = "pueue"
    pueue_config = table.get("pueue_config", "")
    if not isinstance(pueue_config, str):
        problems.append("[governor] pueue_config must be a path")
        pueue_config = ""

    write_effort = table.get("write_effort", True)
    if not isinstance(write_effort, bool):
        problems.append("[governor] write_effort must be true or false")
        write_effort = True
    answer_files = table.get("answer_files", list(DEFAULT_ANSWER_FILES))
    if not isinstance(answer_files, list) or not all(_plain_relative(item) for item in answer_files):
        problems.append("[governor] answer_files must be a list of file names inside the task folder")
        answer_files = list(DEFAULT_ANSWER_FILES)
    log_lines = table.get("log_lines", DEFAULT_LOG_LINES)
    if not _is_int(log_lines) or log_lines < 0:
        problems.append("[governor] log_lines must be a whole number of 0 or more")
        log_lines = DEFAULT_LOG_LINES

    if problems:
        raise ConfigError(problems)
    return GovernorSettings(
        groups=MappingProxyType(groups),
        folder_pattern=pattern,
        brief_files=tuple(brief_files),
        infer=rules,
        warmup_seconds=float(warmup),
        stash_held_queued=stash,
        paused_by_governor=frozenset(paused),
        seats=MappingProxyType(_lane_seats(seats_table or {})),
        pueue_exe=exe.strip(),
        pueue_config=pueue_config.strip(),
        write_effort=write_effort,
        answer_files=tuple(answer_files),
        log_lines=log_lines,
    )


def load_governor_settings(config: Config) -> GovernorSettings:
    """``[governor]`` (and the lane-to-seat map from ``[seats]``) from ``trefoil.toml``."""
    seats = load_extension_table(config.root, "seats")
    return governor_settings_from_table(load_extension_table(config.root, "governor"), config, seats)


def _infer_rules(raw: Any, problems: list[str]) -> tuple[InferRule, ...]:
    if isinstance(raw, Mapping):  # [governor.infer.NAME] tables
        items = [(str(name), value) for name, value in raw.items()]
    elif isinstance(raw, list):  # [[governor.infer]]
        items = [(str(index), value) for index, value in enumerate(raw, start=1)]
    else:
        problems.append("[governor.infer] must be a list of rules or a table of named rules")
        return ()
    rules: list[InferRule] = []
    for name, rule in items:
        where = f"[governor.infer] rule {name}"
        if not isinstance(rule, Mapping):
            problems.append(f"{where} must be a table")
            continue
        before = len(problems)
        for key in rule:
            if key not in {"pattern", "resources", "tags"}:
                problems.append(f"{where} unknown key {key!r}")
        pattern = rule.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            problems.append(f"{where} needs a pattern")
        else:
            try:
                re.compile(pattern)
            except re.error as exc:
                problems.append(f"{where} pattern is not a valid regular expression: {exc}")
        entries: list[str] = []
        resources = rule.get("resources", [])
        if not isinstance(resources, list):
            problems.append(f"{where} resources must be a list")
            resources = []
        for item in resources:
            try:
                kind, value = parse_resource(item)
                entries.append(f"{kind}:{value}")
            except ValueError as exc:
                problems.append(f"{where} {exc}")
        tags = rule.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) and tag.strip() for tag in tags):
            problems.append(f"{where} tags must be a list of names")
            tags = []
        if not entries and not tags and len(problems) == before:
            problems.append(f"{where} adds no resources and no tags")
        if len(problems) == before:
            rules.append(InferRule(pattern, tuple(entries), tuple(tag.strip() for tag in tags), name))
    return tuple(rules)


def _lane_seats(table: Mapping[str, Any]) -> dict[str, str]:
    """Lane -> seat from ``[seats]``; entries in other shapes belong to the seats module and are ignored."""
    seats: dict[str, str] = {}
    if not isinstance(table, Mapping):
        return seats
    for seat in SEATS:
        value = table.get(seat)
        lane = value.get("lane") if isinstance(value, Mapping) else value
        if isinstance(lane, str) and lane.strip():
            seats.setdefault(lane.strip(), seat)
    return seats


# -- task profiles -----------------------------------------------------------------


@dataclass(frozen=True)
class TaskProfile:
    """What the governor knows about one external task, and where each fact came from."""

    lane: str | None  # from [governor.groups]; None outside governed groups
    seat: str | None
    resources: tuple[str, ...]  # normalized "kind:value" entries
    effort: str | None
    effort_reason: str
    estimate_minutes: float
    tags: tuple[str, ...]
    folder: Path | None
    notes: tuple[str, ...] = ()  # files that could not be read, entries that were ignored, and why
    effort_source: str = ""  # file (EFFORT.txt) | card (front matter) | planner | "" (none)
    brief: str = ""  # the brief file's text (a bounded prefix), front matter included
    brief_file: str = ""  # its name in the task folder
    card: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))  # the brief's front matter

    @property
    def demands(self) -> Demands:
        return parse_resources(self.resources)[0]


def find_folder(task: ExternalTask, pattern: str = DEFAULT_FOLDER_PATTERN) -> Path | None:
    """The task folder named in the command, relative to the task's working directory."""
    for command in (task.original_command, task.command):
        match = re.search(pattern, command or "")
        if match and match.group(1):
            raw = match.group(1).strip().strip("\"'")
            if not raw:
                continue
            folder = Path(raw)
            if not folder.is_absolute() and task.path:
                folder = Path(task.path) / folder
            return folder
    return None


def profile(
    task: ExternalTask,
    config: Config,
    settings: GovernorSettings | None = None,
    *,
    effort_tier: EffortTier | None = None,
) -> TaskProfile:
    """Profile one task from its group, its command and the files in its task folder.

    - lane: ``[governor.groups]``;
    - folder: ``folder_pattern`` over the command (default ``--task-dir (\\S+)``);
    - effort: ``EFFORT.txt``, else the card front matter of the brief, else ``effort_tier``
      (asked only for tasks of governed groups);
    - resources: ``RESOURCES.txt`` (one per line), else the card's ``resources``, else
      the ``[governor.infer]`` rules that match the brief; tags come from every matching rule;
    - seat: the card's ``seat``, else the seat ``[seats]`` gives the lane;
    - estimate: the card's ``quota.max_minutes`` or ``time_box_minutes``, else the lane default.
    """
    settings = settings or load_governor_settings(config)
    notes: list[str] = []
    lane = settings.groups.get(task.group)
    folder = find_folder(task, settings.folder_pattern)
    effort_line = resources_lines = None
    brief_name, brief_text = "", ""
    if folder is None:
        notes.append("no task folder in the command")
    elif not _is_dir(folder):
        notes.append(f"task folder {folder} does not exist")
    else:
        effort_line = _first_line(_read_text(folder / EFFORT_FILE, notes))
        resources_lines = _lines(_read_text(folder / RESOURCES_FILE, notes))
        for name in settings.brief_files:
            text = _read_text(folder / name, notes)
            if text is not None:
                brief_name, brief_text = name, text
                break
    front = _front_matter(brief_text, brief_name, notes)
    task_type = front.get("task_type") if isinstance(front.get("task_type"), str) else "general"

    effort, effort_reason, effort_source = _effort(
        effort_line, front, brief_name, brief_text, task_type, lane, effort_tier if lane is not None else None, notes
    )

    matching = [rule for rule in settings.infer if rule.matches(f"{brief_text}\n{task.original_command or task.command}")]
    if resources_lines is not None:
        entries, source = resources_lines, RESOURCES_FILE
    elif "resources" in front:
        entries, source = front["resources"], f"{brief_name} front matter"
        if not isinstance(entries, list):
            notes.append(f"resources in {source} must be a list")
            entries = []
    else:
        entries, source = [item for rule in matching for item in rule.resources], "[governor.infer]"
    resources = _normalized(entries, source, notes)

    tags: list[str] = []
    category = front.get("category")
    if isinstance(category, str) and category.strip():
        tags.append(category.strip())
    if isinstance(front.get("tags"), list):
        tags.extend(str(tag).strip() for tag in front["tags"] if str(tag).strip())
    for rule in matching:
        tags.extend(rule.tags)

    seat = front.get("seat")
    if seat is not None and seat not in SEATS:
        notes.append(f"seat {seat!r} in {brief_name} is not one of: {', '.join(SEATS)}")
        seat = None
    if seat is None and lane is not None:
        seat = settings.seats.get(lane)

    return TaskProfile(
        lane=lane,
        seat=seat,
        resources=resources,
        effort=effort,
        effort_reason=effort_reason,
        estimate_minutes=_estimate(front, config, lane, notes),
        tags=tuple(dict.fromkeys(tags)),
        folder=folder,
        notes=tuple(notes),
        effort_source=effort_source,
        brief=brief_text,
        brief_file=brief_name,
        card=MappingProxyType(dict(front)),
    )


def _effort(
    line: str | None,
    front: Mapping[str, Any],
    brief_name: str,
    brief_text: str,
    task_type: str,
    lane: str | None,
    effort_tier: EffortTier | None,
    notes: list[str],
) -> tuple[str | None, str, str]:
    if line:
        value = line.strip().lower()
        if value in EFFORTS:
            return value, f"{EFFORT_FILE} in the task folder", "file"
        notes.append(f"{EFFORT_FILE} says {line.strip()!r}, not one of: {', '.join(EFFORTS)}")
    value = front.get("effort")
    if value is not None:
        if isinstance(value, str) and value.strip().lower() in EFFORTS:
            return value.strip().lower(), f"effort in {brief_name} front matter", "card"
        notes.append(f"effort {value!r} in {brief_name} is not one of: {', '.join(EFFORTS)}")
    if effort_tier is not None:
        try:
            choice = effort_tier(brief_text, task_type, lane or "")
            chosen, reasons = (choice.effort, choice.reasons) if hasattr(choice, "effort") else choice
        except Exception as exc:  # a planner failure must not stop the governor
            notes.append(f"effort planner failed: {exc}")
        else:
            if chosen in EFFORTS:
                return chosen, "; ".join(reasons) or "chosen by the effort planner", "planner"
            notes.append(f"effort planner chose {chosen!r}, not one of: {', '.join(EFFORTS)}")
    return None, f"no {EFFORT_FILE}, no effort in the card and no planner choice", ""


def _normalized(entries: Iterable[Any], source: str, notes: list[str]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for item in entries:
        try:
            kind, value = parse_resource(item)
        except ValueError as exc:
            notes.append(f"{source}: {exc}")
            continue
        key = kind if kind in ("ram_mb", "vram_mb") else f"{kind}:{value}"
        if key in seen:
            if kind in ("ram_mb", "vram_mb"):
                notes.append(f"{source}: {kind} is given more than once; the first value is used")
            continue
        seen.add(key)
        result.append(f"{kind}:{value}")
    return tuple(result)


def _estimate(front: Mapping[str, Any], config: Config, lane: str | None, notes: list[str]) -> float:
    quota = front.get("quota")
    minutes = quota.get("max_minutes") if isinstance(quota, Mapping) else None
    if minutes is None:
        minutes = front.get("time_box_minutes")
    if minutes is not None:
        if _is_number(minutes) and math.isfinite(minutes) and minutes > 0:
            return float(minutes)
        notes.append(f"time estimate {minutes!r} is not a positive number of minutes")
    return estimate_minutes(Quota(), config.lane(lane) if lane else None)


def _front_matter(text: str, name: str, notes: list[str]) -> Mapping[str, Any]:
    if not text:
        return {}
    match = _FRONT_MATTER.match(text)
    if not match:
        return {}
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        notes.append(f"front matter of {name} is not valid YAML: {str(exc).splitlines()[0]}")
        return {}
    if not isinstance(data, dict):
        notes.append(f"front matter of {name} is not a mapping")
        return {}
    return data


# -- the governor --------------------------------------------------------------------


class QueueClient(Protocol):
    """What the governor needs from an external queue. ``PueueClient`` implements it."""

    def status(self) -> list[ExternalTask]: ...
    def groups(self) -> Mapping[str, GroupState]: ...
    def enqueue(self, task_id: int) -> None: ...
    def start(self, task_id: int) -> None: ...
    def stash(self, task_id: int) -> None: ...
    def set_parallel(self, group: str, n: int) -> None: ...


@dataclass(frozen=True)
class GovernorSnapshot:
    """Everything one tick saw, handed to ``guard_eval``."""

    now: datetime
    mode: str
    hardware: HardwareReading | None
    locks: Mapping[str, LockState]
    tasks: tuple[ExternalTask, ...]
    groups: Mapping[str, GroupState]
    profiles: Mapping[int, TaskProfile]
    running: tuple[int, ...]  # Running task ids
    starting: tuple[int, ...]  # released by the governor, not running yet
    warming: tuple[int, ...]  # started less than warmup_seconds ago, or starting
    lane_running: Mapping[str, int]  # lane -> running and starting tasks in governed groups


GuardEval = Callable[[ExternalTask, TaskProfile, GovernorSnapshot], Iterable[tuple[str, str]]]


@dataclass(frozen=True)
class Decision:
    task_id: int
    action: str  # release | hold | skip
    reasons: tuple[str, ...] = ()  # why held or skipped (empty for a release)
    lane: str | None = None
    status: str = ""  # the task's status in the external queue
    via: str = ""  # the queue command used or planned: enqueue | start (release), stash (hold)
    notes: tuple[str, ...] = ()  # checks that could not be made, guard warnings, profile notes

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task_id,
            "decision": self.action,
            "lane": self.lane,
            "status": self.status,
            "via": self.via,
            "reasons": list(self.reasons),
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class Outcome:
    """What the governor made of a finished task it had not seen before.

    The handling is applied on the release side only: a lane hold (no new starts on the
    lane until ``hold_lane_until``), a reroute suggestion, a guard proposal or a note.
    A finished task is never restarted, and nothing running is touched (D35)."""

    task_id: int
    decision: str  # finished | failed
    lane: str | None = None
    failure_class: str = ""  # a failures.KINDS kind, "ok", or "" when the run was not classified
    handling: str = ""  # failures.HANDLINGS action
    evidence: str = ""
    hold_lane_until: datetime | None = None
    notes: tuple[str, ...] = ()  # reroute suggestion, guard proposal, what to do next

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task_id,
            "decision": self.decision,
            "lane": self.lane,
            "class": self.failure_class,
            "handling": self.handling,
            "evidence": self.evidence,
            "hold_lane_until": to_iso(self.hold_lane_until) if self.hold_lane_until else None,
            "notes": list(self.notes),
        }


# (task, its profile, mode, now) -> what to record for a finished task; see wiring.FinishedTasks
OutcomeHook = Callable[[ExternalTask, "TaskProfile", str, datetime], "Outcome | None"]
LaneHoldSink = Callable[[str, datetime], None]  # persists a lane hold (run mode), e.g. JobQueue.hold_lane


@dataclass(frozen=True)
class TickResult:
    mode: str
    at: datetime
    decisions: tuple[Decision, ...] = ()
    actions_taken: tuple[str, ...] = ()  # queue commands that succeeded, e.g. "enqueue 12", "parallel agents 3"
    errors: tuple[str, ...] = ()  # the queue or the hardware could not be read, or a command failed
    notes: tuple[str, ...] = ()
    outcomes: tuple[Outcome, ...] = ()  # finished tasks seen for the first time

    @property
    def released(self) -> tuple[int, ...]:
        return tuple(decision.task_id for decision in self.decisions if decision.action == RELEASE)

    def decision(self, task_id: int) -> Decision | None:
        return next((decision for decision in self.decisions if decision.task_id == task_id), None)


def make_client(config: Config, settings: GovernorSettings | None = None, run: Callable[..., Any] = subprocess.run) -> PueueClient:
    """The pueue client ``[governor]`` describes: its executable and, when set, its config file."""
    settings = settings or load_governor_settings(config)
    config_path = None
    if settings.pueue_config:
        config_path = Path(settings.pueue_config)
        if not config_path.is_absolute():
            config_path = config.root / config_path
    return PueueClient(settings.pueue_exe, config_path=config_path, run=run)


def external_quota_states(
    config: Config, tasks: Iterable[ExternalTask], groups: Mapping[str, str], now: datetime
) -> dict[str, QuotaState]:
    """Window state per lane with a quota window, from the external queue: a lane's usage
    is the run time of its governed tasks inside the current window (a running task counts
    up to ``now``). Trefoil records no runs of its own in governor mode."""
    tasks = list(tasks)
    states: dict[str, QuotaState] = {}
    for name, lane in config.lanes.items():
        if lane.quota is None or name not in groups.values():
            continue
        start, end = window_bounds(lane.quota, now)
        used = 0.0
        for task in tasks:
            if groups.get(task.group) != name or task.start is None:
                continue
            finish = task.end if task.status == DONE and task.end is not None else now
            if task.status in (RUNNING, PAUSED, DONE):
                used += overlap_minutes(task.start, min(finish, now), start, end)
        states[name] = QuotaState(name, start, end, lane.quota.budget_minutes, used, lane.quota.backfill_minutes,
                                  source="queue")
    return states


def queue_holds(queue: Any) -> HoldsProvider:
    """A holds provider backed by Trefoil's own lane holds (``JobQueue.holds()``)."""

    def holds(lane: str, now: datetime) -> str | None:
        until = queue.holds().get(lane)
        if until is None or until <= now:
            return None
        return f"lane {lane} is out of quota until {until:%Y-%m-%d %H:%M} UTC"

    return holds


class Governor:
    """Admission control for an external queue. See the module docstring."""

    def __init__(
        self,
        config: Config,
        client: QueueClient,
        hardware_backend: HardwareBackend,
        clock: Clock = utcnow,
        lock_specs: Sequence[LockSpec] = (),
        guard_eval: GuardEval | None = None,
        *,
        settings: GovernorSettings | None = None,
        resource_settings: ResourceSettings | None = None,
        holds: HoldsProvider | None = None,
        cpu: CpuAverager | None = None,
        effort_tier: EffortTier | None = None,
        pid_alive: PidAlive | None = None,
        local_tz: tzinfo | None = None,
        paused_by_governor: Iterable[int] = (),
        log_path: Path | None = None,
        outcome_hook: OutcomeHook | None = None,
        hold_lane: LaneHoldSink | None = None,
        record: bool = True,
    ):
        self.config = config
        self.client = client
        self.backend = hardware_backend
        self.lock_specs = tuple(lock_specs)
        self.guard_eval = guard_eval
        self.settings = settings or load_governor_settings(config)
        self.resource_settings = resource_settings or load_resource_settings(config)
        self.holds = holds
        self.cpu = cpu or CpuAverager(window=config.hardware.cpu_samples)
        self.effort_tier = effort_tier
        self.log_path = Path(log_path) if log_path else config.state_dir / LOG_FILE
        self._clock = clock
        self._pid_alive = pid_alive
        self._local_tz = local_tz
        self._resumable = set(self.settings.paused_by_governor) | set(paused_by_governor)
        self._released: dict[int, datetime] = {}  # task id -> when this governor released it (run mode)
        self._parallel_applied = False
        self._last_logged: dict[int, tuple[Any, ...]] = {}
        self._running_profiles: dict[tuple[int, Any], TaskProfile] = {}
        self.outcome_hook = outcome_hook
        self.hold_lane = hold_lane
        self.record = record  # False: nothing is written (decision log, seen list, holds); for `gov explain`
        self.seen_path = self.log_path.parent / SEEN_FILE
        self._seen: dict[str, str] | None = None  # task id -> end time of finished tasks already handled
        self._lane_holds: dict[str, tuple[datetime, str]] = {}  # lane -> (until, why), from finished tasks
        self.tasks: tuple[ExternalTask, ...] = ()  # what the last tick read
        self.last_snapshot: GovernorSnapshot | None = None
        self.last_profiles: Mapping[int, TaskProfile] = MappingProxyType({})

    @classmethod
    def from_config(
        cls,
        config: Config,
        *,
        client: QueueClient | None = None,
        backend: HardwareBackend | None = None,
        clock: Clock = utcnow,
        guard_eval: GuardEval | None = None,
        **kwargs: Any,
    ) -> Governor:
        """A governor wired from ``trefoil.toml``: ``[governor]`` settings and pueue client,
        ``[resources]`` capacities and lock files, and the system hardware backend."""
        settings = kwargs.pop("settings", None) or load_governor_settings(config)
        return cls(
            config,
            client or make_client(config, settings),
            backend or SystemBackend.from_config(config),
            clock,
            load_lock_specs(config),
            guard_eval,
            settings=settings,
            **kwargs,
        )

    @property
    def warmup(self) -> timedelta:
        return timedelta(seconds=self.settings.warmup_seconds)

    def quota_states(self, now: datetime | None = None) -> dict[str, QuotaState]:
        """Quota window state per governed lane, from the tasks the last tick read."""
        return external_quota_states(self.config, self.tasks, self.settings.groups, now or self._clock())

    @property
    def lane_holds(self) -> Mapping[str, tuple[datetime, str]]:
        """Lane holds set by finished tasks this governor handled (lane -> until, why)."""
        return MappingProxyType(dict(self._lane_holds))

    def tick(self, mode: str = SHADOW) -> TickResult:
        """Read everything once, decide for every candidate and, in ``run`` mode, release."""
        if mode not in MODES:
            raise ValueError(f"mode must be one of: {', '.join(MODES)} (got {mode!r})")
        now = self._clock()
        actions: list[str] = []
        errors: list[str] = []
        notes: list[str] = []
        try:
            tasks = list(self.client.status())
            groups = dict(self.client.groups())
        except Exception as exc:  # nothing is released when the queue cannot be read
            result = TickResult(mode, now, errors=(f"cannot read the queue: {exc}",))
            self._log_tick(result, {})
            return result
        self.tasks = tuple(tasks)
        if not self.settings.groups:
            notes.append("no governed groups: set [governor.groups] to map queue groups to lanes")
        if mode == RUN and not self._parallel_applied:
            self._apply_parallel(groups, actions, errors, notes)
        else:
            notes.extend(self._parallel_drift(groups))
        reading = self._read_hardware(errors)
        locks = read_locks(self.lock_specs, now, self._pid_alive, self._local_tz)

        by_id = {task.id: task for task in tasks}
        profiles = {task.id: self._profile(task) for task in tasks if task.status not in (DONE,)}
        self._forget_started(by_id, now)
        outcomes = self._finished(tasks, mode, now, errors)
        tick = _TickState(self, now, by_id, profiles, groups)

        snapshot = GovernorSnapshot(
            now=now, mode=mode, hardware=reading, locks=MappingProxyType(dict(locks)), tasks=tuple(tasks),
            groups=MappingProxyType(dict(groups)), profiles=MappingProxyType(profiles),
            running=tuple(task.id for task in tasks if task.status == RUNNING),
            starting=tuple(self._released), warming=tuple(tick.warming_ids),
            lane_running=MappingProxyType(dict(tick.lane_counts())),
        )
        self.last_snapshot = snapshot
        self.last_profiles = MappingProxyType(profiles)

        candidates = sorted(
            (task for task in tasks
             if task.status in (STASHED, QUEUED, PAUSED) and self.settings.groups.get(task.group)
             and task.id not in self._released),
            key=lambda task: (-task.priority, task.id),
        )
        decisions: list[Decision] = []
        taken: dict[int, bool] = {}
        for task in candidates:
            decision = self._assess(task, profiles[task.id], tick, snapshot, reading, locks)
            done = False
            if decision.action == RELEASE and mode == RUN:
                decision = self._write_effort(decision, profiles[task.id])
                if decision.action != RELEASE:
                    tick.released_lanes.pop(decision.lane or "", None)
            elif decision.action == RELEASE and profiles[task.id].effort_source == "planner" and self.settings.write_effort:
                decision = replace(decision, notes=decision.notes + (f"shadow mode: {EFFORT_FILE} is not written",))
            if decision.action == RELEASE:
                if mode == RUN:
                    done = self._call(decision.via, task.id, actions, errors)
                    if done:
                        self._released[task.id] = now
                        self._resumable.discard(task.id)
                    else:
                        decision = replace(decision, notes=decision.notes + (f"{decision.via} {task.id} failed",))
                tick.add_started(task)
            elif decision.action == HOLD and mode == RUN and task.status == QUEUED and self.settings.stash_held_queued:
                done = self._call("stash", task.id, actions, errors)
                decision = replace(decision, via="stash" if done else "")
            decisions.append(decision)
            taken[task.id] = done
        result = TickResult(mode, now, tuple(decisions), tuple(actions), tuple(errors), tuple(notes), tuple(outcomes))
        self._log_tick(result, taken, by_id)
        return result

    # -- one candidate -----------------------------------------------------------

    def _assess(
        self,
        task: ExternalTask,
        task_profile: TaskProfile,
        tick: _TickState,
        snapshot: GovernorSnapshot,
        reading: HardwareReading | None,
        locks: Mapping[str, LockState],
    ) -> Decision:
        lane = task_profile.lane or ""
        notes = list(task_profile.notes)
        if task_profile.effort_source == "planner":
            notes.append(f"effort {task_profile.effort} chosen by the planner: {task_profile.effort_reason}")
        base = Decision(task.id, SKIP, lane=lane, status=task.status)
        if task.status == STASHED and task.enqueue_at is not None and task.enqueue_at > tick.now:
            return replace(base, reasons=(
                f"the queue enqueues it by itself at {task.enqueue_at:%Y-%m-%d %H:%M} UTC (delayed when submitted)",
            ), notes=tuple(notes))
        if task.status == PAUSED and task.id not in self._resumable:
            return replace(base, reasons=(
                "paused outside the governor; only tasks paused on its behalf are resumed",
            ), notes=tuple(notes))

        guard_holds: list[str] = []
        refusals: list[str] = []
        for action, reason in self._guards(task, task_profile, snapshot):
            if action == "refuse":
                refusals.append(f"refused by a guard: {reason}")
            elif action == "warn":
                notes.append(f"guard warning: {reason}")
            elif action == "hold":
                guard_holds.append(reason)
            elif action.startswith("require:"):
                needed = action.split(":", 1)[1].strip()
                folder = task_profile.folder
                if not needed or folder is None or not (folder / needed).exists():
                    # a guard hit's own wording already names the file it needs
                    guard_holds.append(reason if needed and needed in reason
                                       else f"needs {needed or 'an approval file'} in the task folder: {reason}")
            else:
                guard_holds.append(f"a guard returned the unknown action {action!r}: {reason}")
        if refusals:
            return replace(base, reasons=tuple(refusals), notes=tuple(notes))

        reasons: list[str] = []
        if reading is None:
            reasons.append("no hardware reading; nothing is released without one")
        group = snapshot.groups.get(task.group)
        if group is not None and group.status == "Paused":
            reasons.append(f"group {task.group} is paused")
        if group is not None and group.parallel:
            in_group = tick.group_counts.get(task.group, 0)
            if in_group >= group.parallel:
                reasons.append(f"group {task.group} runs {in_group} of its {group.parallel} parallel tasks")
        reasons.extend(tick.dependency_reasons(task))
        reasons.extend(cap_reasons(tick.view(task), tick.views, self.config, tick.now, tick.finished_runs))
        if lane in tick.released_lanes:
            reasons.append(f"lane {lane} already released task {tick.released_lanes[lane]} in this pass")
        held = None
        if self.holds is not None:
            try:
                held = self.holds(lane, tick.now)
            except Exception as exc:
                held = f"quota holds could not be read: {exc}"
            if held:
                reasons.append(held)
        own_hold = self._lane_holds.get(lane)
        if not held and own_hold is not None and own_hold[0] > tick.now:
            reasons.append(own_hold[1])

        demands = tick.demands(task)
        if task.status == PAUSED:
            demands = demands.without_amounts()
            notes.append("a paused task already holds its memory; only its slots, locks and limits are checked")
        members = [item for item in (task.label, task_profile.folder.name if task_profile.folder else None) if item]
        fit = check(
            demands, tick.occupying_except(task.id), reading, tick.warming, locks, self.config.thresholds,
            settings=self.resource_settings, members=members,
        )
        reasons.extend(fit.reasons)
        notes.extend(note for note in fit.notes if reading is not None or not note.startswith("hardware"))
        reasons.extend(guard_holds)
        if reasons:
            return replace(base, action=HOLD, reasons=tuple(reasons), notes=tuple(notes))
        tick.released_lanes[lane] = task.id
        return replace(base, action=RELEASE, via=_RELEASE_VIA[task.status], notes=tuple(notes))

    def _guards(self, task: ExternalTask, task_profile: TaskProfile, snapshot: GovernorSnapshot) -> list[tuple[str, str]]:
        if self.guard_eval is None:
            return []
        try:
            results = [item for hit in self.guard_eval(task, task_profile, snapshot) if (item := _guard_item(hit))]
        except Exception as exc:  # a broken guard holds the task rather than letting it through
            return [("hold", f"guard check failed: {exc}")]
        return results

    def _write_effort(self, decision: Decision, task_profile: TaskProfile) -> Decision:
        """Run mode, just before a release: a tier the planner chose goes to EFFORT.txt (and
        its reasons to EFFORT_REASON.txt), so the task's own launcher reads the same tier
        the governor reported. An existing file is never overwritten. A tier that cannot be
        written holds the task rather than letting it start without one."""
        if task_profile.effort_source != "planner" or not self.settings.write_effort or task_profile.folder is None:
            return decision
        target = task_profile.folder / EFFORT_FILE
        try:
            if target.exists():
                return decision
            with target.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(f"{task_profile.effort}\n")
            reasons = [part.strip() for part in task_profile.effort_reason.split(";") if part.strip()]
            reason_file = task_profile.folder / EFFORT_REASON_FILE
            if not reason_file.exists():
                reason_file.write_text("".join(f"{line}\n" for line in reasons), encoding="utf-8", newline="\n")
        except FileExistsError:
            return decision
        except OSError as exc:
            return replace(decision, action=HOLD, via="", reasons=(
                f"cannot write {EFFORT_FILE} with the planner's tier {task_profile.effort}: {exc.strerror or exc}",))
        return replace(decision, notes=decision.notes + (f"wrote {EFFORT_FILE}: {task_profile.effort}",))

    # -- finished tasks --------------------------------------------------------------

    def _finished(self, tasks: Sequence[ExternalTask], mode: str, now: datetime, errors: list[str]) -> list[Outcome]:
        """Hand each finished task of a governed group to ``outcome_hook`` once. On the very
        first run (no seen list yet) the tasks that are already finished are only recorded
        as seen: old failures must not hold lanes or write proposals now."""
        if not self.record or self.outcome_hook is None:
            return []
        first_run = self._seen is None and not self.seen_path.exists()
        seen = self._load_seen()
        done = {str(task.id): to_iso(task.end) if task.end else "" for task in tasks
                if task.status == DONE and self.settings.groups.get(task.group)}
        outcomes: list[Outcome] = []
        changed = first_run
        for task in tasks:
            key = str(task.id)
            if key not in done or seen.get(key) == done[key]:
                continue
            seen[key] = done[key]
            changed = True
            if first_run:
                continue
            try:
                outcome = self.outcome_hook(task, self._profile(task), mode, now)
            except Exception as exc:  # one unreadable task must not stop the governor
                errors.append(f"cannot classify finished task {task.id}: {exc}")
                continue
            if outcome is None:
                continue
            outcomes.append(outcome)
            if outcome.hold_lane_until is not None and outcome.lane and outcome.hold_lane_until > now:
                until = outcome.hold_lane_until
                why = (f"lane {outcome.lane} is held until {until:%Y-%m-%d %H:%M} UTC: task {task.id} "
                       f"ended with {outcome.failure_class or outcome.decision} ({outcome.evidence})")
                current = self._lane_holds.get(outcome.lane)
                if current is None or current[0] < until:
                    self._lane_holds[outcome.lane] = (until, why)
                if mode == RUN and self.hold_lane is not None:
                    try:
                        self.hold_lane(outcome.lane, until)
                    except Exception as exc:
                        errors.append(f"cannot record the hold of lane {outcome.lane}: {exc}")
        for key in [key for key in seen if key not in done]:
            del seen[key]  # gone from the queue (cleaned); a reused id is new work
            changed = True
        if changed:
            self._save_seen(seen)
        return outcomes

    def _load_seen(self) -> dict[str, str]:
        if self._seen is None:
            self._seen = {}
            try:
                data = json.loads(self.seen_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            if isinstance(data, Mapping) and isinstance(data.get("seen"), Mapping):
                self._seen = {str(key): str(value) for key, value in data["seen"].items()}
        return self._seen

    def _save_seen(self, seen: Mapping[str, str]) -> None:
        try:
            _ensure_state_dir(self.seen_path.parent)
            temp = self.seen_path.with_suffix(".tmp")
            temp.write_text(json.dumps({"seen": dict(seen)}, indent=1, sort_keys=True) + "\n", encoding="utf-8")
            temp.replace(self.seen_path)
        except OSError:
            pass  # handled again next time; outcomes are idempotent records

    # -- inputs ------------------------------------------------------------------------

    def _profile(self, task: ExternalTask) -> TaskProfile:
        if task.status != RUNNING:
            return profile(task, self.config, self.settings, effort_tier=self.effort_tier)
        key = (task.id, task.start)  # a running task's declarations are read once
        if key not in self._running_profiles:
            self._running_profiles[key] = profile(task, self.config, self.settings, effort_tier=self.effort_tier)
        return self._running_profiles[key]

    def _read_hardware(self, errors: list[str]) -> HardwareReading | None:
        try:
            reading = self.backend.read()
        except Exception as exc:
            errors.append(f"cannot read the hardware: {exc}")
            return None
        self.cpu.add(reading.cpu_percent)
        if reading.cpu_avg_percent is None:
            reading = replace(reading, cpu_avg_percent=self.cpu.average)
        return reading

    def _forget_started(self, by_id: Mapping[int, ExternalTask], now: datetime) -> None:
        """A released task stops counting as starting once it runs, finishes, leaves the
        queue, or has waited longer than the warm-up (then it is a candidate again)."""
        for task_id, at in list(self._released.items()):
            task = by_id.get(task_id)
            if task is None or task.status not in (QUEUED, PAUSED) or now - at > self.warmup:
                del self._released[task_id]
        live = {(task.id, task.start) for task in by_id.values() if task.status == RUNNING}
        for key in list(self._running_profiles):
            if key not in live:
                del self._running_profiles[key]

    def _lane_cap(self, lane_name: str) -> int | None:
        lane = self.config.lane(lane_name)
        return lane.max_parallel if lane is not None else None

    def _apply_parallel(self, groups: dict[str, GroupState], actions: list[str], errors: list[str], notes: list[str]) -> None:
        """Run mode, first tick: each governed group's parallel becomes its lane cap."""
        ok = True
        for group, lane in self.settings.groups.items():
            cap = self._lane_cap(lane)
            if cap is None:
                notes.append(f"group {group}: lane {lane} has no max_parallel, so its parallel setting is left alone")
                continue
            state = groups.get(group)
            if state is None:
                notes.append(f"group {group} is not in the queue")
                continue
            if state.parallel == cap:
                continue
            try:
                self.client.set_parallel(group, cap)
            except Exception as exc:
                errors.append(f"parallel {group} {cap} failed: {exc}")
                ok = False
            else:
                actions.append(f"parallel {group} {cap}")
                groups[group] = GroupState(state.status, cap)  # this tick already decides with the new limit
        self._parallel_applied = ok

    def _parallel_drift(self, groups: Mapping[str, GroupState]) -> list[str]:
        drift = []
        for group, lane in self.settings.groups.items():
            cap, state = self._lane_cap(lane), groups.get(group)
            if cap is not None and state is not None and state.parallel != cap:
                drift.append(f"group {group} parallel is {state.parallel}, lane {lane} cap is {cap}")
        return drift

    def _call(self, via: str, task_id: int, actions: list[str], errors: list[str]) -> bool:
        method = {"enqueue": self.client.enqueue, "start": self.client.start, "stash": self.client.stash}[via]
        try:
            method(task_id)
        except Exception as exc:
            errors.append(f"{via} {task_id} failed: {exc}")
            return False
        actions.append(f"{via} {task_id}")
        return True

    # -- decision log ----------------------------------------------------------------

    def _log_tick(self, result: TickResult, taken: Mapping[int, bool], by_id: Mapping[int, ExternalTask] | None = None) -> None:
        at = to_iso(result.at)
        records: list[dict[str, Any]] = []
        for action in result.actions_taken:
            if action.startswith("parallel "):
                group, value = action[len("parallel "):].rsplit(" ", 1)
                records.append({"at": at, "mode": result.mode, "event": "parallel", "group": group, "value": int(value)})
        for error in result.errors:
            records.append({"at": at, "mode": result.mode, "event": "error", "detail": error})
        for outcome in result.outcomes:
            task = (by_id or {}).get(outcome.task_id)
            record = {"at": at, "mode": result.mode, "event": "outcome", **outcome.to_dict(), "taken": True}
            if task is not None:
                record["group"] = task.group
                record["label"] = task.label
                record["result"] = task.describe()
            records.append(record)
        for decision in result.decisions:
            key = (result.mode, decision.action, decision.reasons, decision.via)
            if decision.action != RELEASE and self._last_logged.get(decision.task_id) == key:
                continue  # unchanged since the last tick
            self._last_logged[decision.task_id] = key
            task = (by_id or {}).get(decision.task_id)
            record = {"at": at, "mode": result.mode, **decision.to_dict(), "taken": bool(taken.get(decision.task_id))}
            if task is not None:
                record["group"] = task.group
                record["label"] = task.label
            records.append(record)
        if not records or not self.record:
            return
        try:
            _ensure_state_dir(self.log_path.parent)
            with self.log_path.open("a", encoding="utf-8") as stream:
                for record in records:
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass  # the decisions are still returned; a full disk must not stop the governor


class _TickState:
    """What one tick has counted so far: running and starting tasks, including the ones
    it released itself, so later candidates in the same tick see them. Everything is keyed
    by task id, so a task is never counted twice."""

    def __init__(self, governor: Governor, now: datetime, by_id: Mapping[int, ExternalTask],
                 profiles: Mapping[int, TaskProfile], groups: Mapping[str, GroupState]):
        self.governor = governor
        self.now = now
        self.by_id = by_id
        self.profiles = profiles
        self.groups = groups
        self.released_lanes: dict[str, int] = {}
        self._occupying: dict[int, Demands] = {}  # slots and locks in use, with the memory still to come
        self._warming: dict[int, Demands] = {}
        self._views: dict[int, JobView] = {}  # governed running and starting tasks, for the lane caps
        self._groups: dict[int, str] = {}  # running and starting tasks, for the group limits
        warmup = governor.warmup
        for task in by_id.values():
            if task.status == RUNNING:
                self._count(task, warming=task.start is not None and now - task.start < warmup)
            elif task.id in governor._released:
                self._count(task, warming=True)
            elif task.status == PAUSED:
                # suspended mid-run: it keeps its slots and locks (and its memory is in the reading)
                self._occupying[task.id] = self.demands(task).without_amounts()

    def _count(self, task: ExternalTask, warming: bool) -> None:
        demands = self.demands(task)
        if task.status == PAUSED:
            demands = demands.without_amounts()  # a paused task's memory is already in the reading
        self._occupying[task.id] = demands
        if warming:
            self._warming[task.id] = demands
        self._groups[task.id] = task.group
        if self.governor.settings.groups.get(task.group):
            self._views[task.id] = self.view(task)

    def add_started(self, task: ExternalTask) -> None:
        self._count(task, warming=True)

    @property
    def views(self) -> list[JobView]:
        return list(self._views.values())

    @property
    def warming(self) -> list[Demands]:
        return list(self._warming.values())

    @property
    def warming_ids(self) -> list[int]:
        return list(self._warming)

    @property
    def group_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for group in self._groups.values():
            counts[group] = counts.get(group, 0) + 1
        return counts

    def occupying_except(self, task_id: int) -> list[Demands]:
        return [demands for other, demands in self._occupying.items() if other != task_id]

    def lane_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for view in self._views.values():
            counts[view.lane] = counts.get(view.lane, 0) + 1
        return counts

    def demands(self, task: ExternalTask) -> Demands:
        task_profile = self.profiles.get(task.id)
        demands = task_profile.demands if task_profile else Demands()
        if demands.wants_gpu and (demands.ram_mb == 0 or demands.vram_mb == 0):
            estimate = self.governor.config.estimate("gpu-heavy")  # a GPU task that gave no amounts
            demands = replace(demands, ram_mb=demands.ram_mb or estimate.ram_mb,
                              vram_mb=demands.vram_mb or estimate.gpu_vram_mb, gpu=True)
        return demands

    def view(self, task: ExternalTask) -> JobView:
        task_profile = self.profiles.get(task.id)
        return JobView(
            id=str(task.id),
            lane=self.governor.settings.groups.get(task.group, ""),
            resource_class="gpu-heavy" if self.demands(task).wants_gpu else "light",
            window_policy="normal",
            estimate_minutes=task_profile.estimate_minutes if task_profile else estimate_minutes(Quota(), None),
            started_at=task.start,
        )

    def finished_runs(self, lane: str, since: datetime) -> list[tuple[datetime, datetime]]:
        groups = self.governor.settings.groups
        return [
            (task.start, task.end) for task in self.by_id.values()
            if task.status == DONE and task.start and task.end and task.end >= since and groups.get(task.group) == lane
        ]

    def dependency_reasons(self, task: ExternalTask) -> list[str]:
        reasons = []
        for dependency in task.dependencies:
            other = self.by_id.get(dependency)
            if other is None:
                reasons.append(f"waits for task {dependency}, which is not in the queue")
            elif other.status != DONE:
                reasons.append(f"waits for task {dependency} ({other.describe()})")
            elif not other.succeeded:
                reasons.append(f"task {dependency} did not succeed ({other.describe()})")
        return reasons


# -- small helpers ---------------------------------------------------------------------


def _guard_item(hit: Any) -> tuple[str, str] | None:
    """``(action, reason)``, or a hit object with ``action`` (and ``effect``, ``describe()``)
    such as ``guards.GuardHit``. A hit whose effect is ``pass`` (a met requirement) is dropped."""
    if isinstance(hit, tuple):
        if len(hit) != 2:
            raise TypeError(f"a guard result must be (action, reason), got {hit!r}")
        return str(hit[0]).strip(), str(hit[1])
    action = getattr(hit, "action", None)
    if action is None:
        raise TypeError(f"a guard result must be (action, reason) or a hit with an action, got {hit!r}")
    if getattr(hit, "effect", None) == "pass":
        return None
    reason = hit.describe() if callable(getattr(hit, "describe", None)) else str(getattr(hit, "reason", ""))
    return str(action).strip(), reason


def _ensure_state_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    if directory.name == STATE_DIR:
        ignore = directory / ".gitignore"
        if not ignore.exists():
            try:
                with ignore.open("x", encoding="utf-8") as stream:
                    stream.write("*\n")
            except FileExistsError:
                pass


def _read_text(path: Path, notes: list[str]) -> str | None:
    """The file's text, or ``None`` when it does not exist. Never reads more than a bounded prefix."""
    try:
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(_READ_LIMIT)
    except OSError as exc:
        notes.append(f"cannot read {path.name}: {exc.strerror or exc}")
        return None
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return raw.decode(encoding, errors="replace").replace("\r\n", "\n")


def _first_line(text: str | None) -> str | None:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return None


def _lines(text: str | None) -> list[str] | None:
    if text is None:
        return None
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _plain_relative(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    parts = Path(value).parts
    return not Path(value).is_absolute() and ".." not in parts and not value.startswith(("/", "\\"))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
