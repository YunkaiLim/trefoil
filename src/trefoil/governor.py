"""Governor mode: decide when tasks of an external queue may start, and release them.

The external queue (pueue) owns task state and processes. Trefoil owns admission
decisions and their reasons (D33). The governor only ever releases work: it enqueues
a stashed task, starts or resumes one by id, stashes a queued task it holds, and sets
a governed group's parallel limit. Opted-in lanes can submit a new copy after a
quota stop (D41). It never pauses, kills or signals a task (D35).

One ``Governor.tick`` reads the queue, the hardware (with an averaged CPU), the lock
files and the quota holds, then walks the candidates (stashed, queued, or paused on
the governor's behalf) by priority and id, and releases at most one task per lane.
``shadow`` mode computes and logs the same decisions without calling any release
command. Every decision goes to ``<state_dir>/governor.jsonl``.
"""

from __future__ import annotations

import inspect
import json
import math
import re
import subprocess
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

import yaml

from trefoil import (confignotes, danger, debt, diskwatch, failures, gpuslot, groupwatch, ordering, ownerwords,
                     pausewatch, report, research, routing, unreleased)
from trefoil.cards import EFFORTS, SEATS, Quota, parse_resource
from trefoil.config import CONFIG_FILE, STATE_DIR, Config, ConfigError, Lane, load_extension_table
from trefoil.executors.pueue import DONE, PAUSED, QUEUED, RUNNING, STASHED, ExternalTask, GroupState, PueueClient
from trefoil.hardware.averager import CpuAverager
from trefoil.hardware.base import HardwareBackend, HardwareReading
from trefoil.hardware.system import SystemBackend
from trefoil.locks import LockSpec, LockState, PidAlive, load_lock_specs, read_locks
from trefoil.quota import QuotaState, estimate_minutes, overlap_minutes, window_bounds
from trefoil.resources import GPU_SLOT, Demands, ResourceSettings, check, load_resource_settings, parse_resources
from trefoil.scheduler import JobView, cap_reasons
from trefoil.timeutil import Clock, from_iso, to_iso, utcnow

SHADOW = "shadow"
RUN = "run"
MODES = (SHADOW, RUN)
RELEASE = "release"
HOLD = "hold"
SKIP = "skip"
# the task folder after --task-dir: double-quoted, single-quoted (paths with spaces) or bare
DEFAULT_FOLDER_PATTERN = r"""--task-dir[ =](?:"([^"]+)"|'([^']+)'|(\S+))"""
DEFAULT_BRIEF_FILES = ("TASK.md", "BRIEF.md", "CARD.md")
DEFAULT_WARMUP_SECONDS = 60.0
MAX_WARMUP_SECONDS = 86400  # one day; larger values only overflow the clock arithmetic
LOG_FILE = "governor.jsonl"
CONFIG_NOTES_EVENT = "config_notes"  # decision-log row: the notes about the config, written once per config load (D48)
SEEN_FILE = "governor_seen.json"  # finished tasks whose outcome run mode already handled
SHADOW_SEEN_FILE = "governor_seen.shadow.json"  # the same for shadow mode, so shadow never uses up run's outcomes
RESUMED_FILE = "governor_resumed.json"  # paused_by_governor ids already resumed once; never resumed again
SCALE_FILE = "governor_scale.json"  # mode -> lane -> the cap its [lanes.X.scale] bands set last
SCALE_GROUPS_KEY = "run_groups"  # in SCALE_FILE: group -> {"owner": its parallel before scaling, "set": the last one set}
SUCCEEDED_FILE = "governor_succeeded.json"  # tasks seen ending with success, for `after` once the queue cleaned them
OFF_REQUEST_FILE = "governor_off_request.json"  # finished tasks whose result does not meet the owner's request (D49)
SUCCEEDED_KEEP = 5000  # the newest entries kept in SUCCEEDED_FILE
DISK_WARN_EVENT = "disk_warn"  # decision-log row: a task folder began to grow faster than the warning
HOLDS_READ_LIMIT = 2 * 1024 * 1024  # bytes of the decision log read to restore lane holds at start
EFFORT_FILE = "EFFORT.txt"
EFFORT_REASON_FILE = "EFFORT_REASON.txt"
RESOURCES_FILE = "RESOURCES.txt"
DEFAULT_ANSWER_FILES = ("REPORT.md", "NEEDS_LEAD.md")
DEFAULT_LOG_LINES = 200
DEFAULT_TAKEOVER_AGREEMENT_MIN = 95.0  # percent; `gov agreement` says "ready to take over" only above it
FINISHED = "finished"
FAILED = "failed"
_RELEASE_VIA = {STASHED: "enqueue", QUEUED: "start", PAUSED: "start"}
_READ_LIMIT = 256 * 1024  # bytes read from any one file in a task folder
_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)

HoldsProvider = Callable[[str, datetime], "str | None"]  # (lane, now) -> why the lane is held, or None
# (candidates, their profiles, now) -> candidate ids in the order to assess them (see wiring.plan_order)
CandidateOrder = Callable[[Sequence[ExternalTask], Mapping[int, "TaskProfile"], datetime], Sequence[int]]
ModelFor = Callable[[str, str], str]  # (lane, effort) -> the model that tier becomes on the lane, described
# (brief, task_type, lane) -> (effort, reasons), or an object with .effort and .reasons (effort.EffortChoice).
# A callable that also takes the keywords ``priority`` and ``critical`` gets the task's queue
# priority and the card's ``critical: true`` (so the planner never lowers critical work).
EffortTier = Callable[..., Any]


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
    folder_pattern: str = DEFAULT_FOLDER_PATTERN  # regex over the command; the first group that matched is the folder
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
    raise_parallel: bool = False  # run mode may also raise a group's parallel up to the lane cap (else only lower it)
    takeover_agreement_min: float = DEFAULT_TAKEOVER_AGREEMENT_MIN  # percent shadow must agree before `gov agreement` says ready
    order_file: str = ""  # TOML or JSON list of task ids or card ids released first, relative to the project root
    disk: diskwatch.DiskSettings = diskwatch.DiskSettings()  # disk_sample_minutes, disk_warn_gb_per_hour, disk_scan_entries
    owner_words: str = "hold"  # hold | note | off: the brief's verbatim owner request against the seals (D49)
    request_screen: str = "hold"  # strict | hold | note | off: a result's "Request check" against the request (D49)
    handoff_order: str = "hold"  # hold | note | off: the owner's words first, then each analyst's section (D51)
    unset_holds: frozenset[str] = frozenset()  # of those (and "[entropy] check"), the keys trefoil.toml leaves unset:
    #                                            they hold only briefs whose owner request is sealed (D74)
    analysis_from: tuple[str, ...] = ()  # lanes whose "## Analysis from <lane>" must follow the owner's words
    analysis_exempt_seats: tuple[str, ...] = ("commander",)  # seats that write the analysis, so need none yet
    research: research.ResearchSettings = field(default_factory=research.ResearchSettings)  # [governor.research]
    # answer_grace_seconds, exit_codes, partial_markers: how a finished run's files and exit code are read (D76)
    reading: failures.ReadingSettings = field(default_factory=failures.ReadingSettings)
    # [governor.groups_paused]: group -> "hold" (default) | "force-start": a paused group's tasks are
    # released one by one with `pueue start <id>`, and the group is never resumed (issue 47, D77)
    groups_paused: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def force_starts(self, group: str, state: GroupState | None) -> bool:
        """True when ``group`` is paused in the queue and the owner set it to ``"force-start"``."""
        return groupwatch.force_starts(self.groups_paused, group, state)


def governor_settings_from_table(
    table: Mapping[str, Any], config: Config, seats_table: Mapping[str, Any] | None = None
) -> GovernorSettings:
    """Read and validate ``[governor]``::

        [governor]
        pueue_exe = "pueue"
        pueue_config = ""          # the daemon's config file, if not pueue's default
        warmup_seconds = 60
        folder_pattern = '--task-dir (\\S+)'   # default also reads "quoted paths with spaces"
        brief_files = ["TASK.md"]
        stash_held_queued = true
        paused_by_governor = []
        write_effort = true        # run mode writes the planner's tier to EFFORT.txt before a release
        answer_files = ["REPORT.md", "NEEDS_LEAD.md"]   # a finished task's final answer
        answer_grace_seconds = 120 # a file counts for a run written from its start - 120 s to its end + 120 s
        exit_codes = {}            # a wrapper's exit codes as failure kinds: { 10 = "blocked", 20 = "quota" }
        partial_markers = ["partial", "blocked", "not done"]   # a done marker that opens so is `partial`
        log_lines = 200            # lines of a finished task's queue log read to classify it
        raise_parallel = false     # true: run mode may raise a group's parallel up to the lane cap
        takeover_agreement_min = 95   # percent of shadow decisions that must match reality (`gov agreement`)
        order_file = ""            # "release-order.toml": order = [12, "level-07"]; listed tasks go first, unlisted = "hold" or "after"
        disk_sample_minutes = 0    # 10: measure each running task's folder every 10 minutes (0 = off)
        disk_warn_gb_per_hour = 0  # 5: say so once when a task folder grows faster than this (0 = no warning)
        disk_scan_entries = 20000  # directory entries read per folder per sample, at most

        [governor.groups]          # external group -> Trefoil lane
        agents = "codex"

        [governor.groups_paused]   # while the queue has the group paused: "hold" (default) | "force-start"
        agents = "hold"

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
             "pueue_exe", "pueue_config", "write_effort", "answer_files", "log_lines", "raise_parallel",
             "owner_words", "request_screen", "handoff_order", "analysis_from", "analysis_exempt_seats", "research",
             "takeover_agreement_min", "order_file", "disk_sample_minutes", "disk_warn_gb_per_hour", "disk_scan_entries",
             "answer_grace_seconds", "exit_codes", "partial_markers", "groups_paused"}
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

    groups_paused: dict[str, str] = {}
    raw_paused = table.get("groups_paused", {})
    if not isinstance(raw_paused, Mapping):
        problems.append('[governor.groups_paused] must be a table of group = "hold" or "force-start"')
        raw_paused = {}
    for group, value in raw_paused.items():
        if value not in groupwatch.MODES:
            problems.append(f'[governor.groups_paused] {group} must be "hold" or "force-start"')
        elif str(group) not in raw_groups:
            problems.append(f"[governor.groups_paused] {group} is not a governed group in [governor.groups]")
        else:
            groups_paused[str(group)] = value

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
    if not _is_number(warmup) or not math.isfinite(warmup) or not 0 <= warmup <= MAX_WARMUP_SECONDS:
        problems.append(f"[governor] warmup_seconds must be a number from 0 to {MAX_WARMUP_SECONDS}")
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
    raise_parallel = table.get("raise_parallel", False)
    if not isinstance(raise_parallel, bool):
        problems.append("[governor] raise_parallel must be true or false")
        raise_parallel = False
    takeover = table.get("takeover_agreement_min", DEFAULT_TAKEOVER_AGREEMENT_MIN)
    if not _is_number(takeover) or not math.isfinite(takeover) or not 0 <= takeover <= 100:
        problems.append("[governor] takeover_agreement_min must be a percentage from 0 to 100")
        takeover = DEFAULT_TAKEOVER_AGREEMENT_MIN
    order_file = table.get("order_file", "")
    if not isinstance(order_file, str):
        problems.append("[governor] order_file must be a path to a TOML or JSON file")
        order_file = ""
    elif order_file.strip() and Path(order_file.strip()).suffix.lower() not in (".toml", ".json"):
        problems.append("[governor] order_file must end in .toml or .json")
        order_file = ""
    disk_numbers: dict[str, float] = {}
    for key in ("disk_sample_minutes", "disk_warn_gb_per_hour"):
        value = table.get(key, 0)
        if not _is_number(value) or not math.isfinite(value) or value < 0:
            problems.append(f"[governor] {key} must be a number of 0 or more")
            value = 0
        disk_numbers[key] = float(value)
    scan_entries = table.get("disk_scan_entries", diskwatch.DEFAULT_ENTRIES)
    if not isinstance(scan_entries, int) or isinstance(scan_entries, bool) or scan_entries < 1:
        problems.append("[governor] disk_scan_entries must be a whole number of 1 or more")
        scan_entries = diskwatch.DEFAULT_ENTRIES
    owner_words = table.get("owner_words", "hold")
    if owner_words not in ownerwords.CHECK_MODES:
        problems.append(f"[governor] owner_words must be one of: {', '.join(ownerwords.CHECK_MODES)}")
        owner_words = "hold"
    request_screen = table.get("request_screen", "hold")
    if request_screen not in ownerwords.SCREEN_MODES:
        problems.append(f"[governor] request_screen must be one of: {', '.join(ownerwords.SCREEN_MODES)}")
        request_screen = "hold"
    handoff_order = table.get("handoff_order", "hold")
    if handoff_order not in ownerwords.CHECK_MODES:
        problems.append(f"[governor] handoff_order must be one of: {', '.join(ownerwords.CHECK_MODES)}")
        handoff_order = "hold"
    analysis_from = table.get("analysis_from", [])
    if not isinstance(analysis_from, list) or not all(isinstance(item, str) and item.strip() for item in analysis_from):
        problems.append("[governor] analysis_from must be a list of lane names")
        analysis_from = []
    for lane in analysis_from:
        if config.lane(lane.strip()) is None:
            problems.append(f"[governor] analysis_from names an unknown lane {lane!r}")
    exempt = table.get("analysis_exempt_seats", ["commander"])
    if not isinstance(exempt, list) or not all(isinstance(item, str) and item.strip() in SEATS for item in exempt):
        problems.append(f"[governor] analysis_exempt_seats must be a list of seats ({', '.join(SEATS)})")
        exempt = ["commander"]
    research_settings = research.research_from_table(table.get("research"), tuple(config.lanes), groups, config.root,
                                                     problems)
    reading = failures.reading_from_table(table, problems)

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
        raise_parallel=raise_parallel,
        takeover_agreement_min=float(takeover),
        order_file=order_file.strip(),
        disk=diskwatch.DiskSettings(disk_numbers["disk_sample_minutes"], disk_numbers["disk_warn_gb_per_hour"], scan_entries),
        owner_words=owner_words,
        request_screen=request_screen,
        handoff_order=handoff_order,
        unset_holds=frozenset(key for key in ownerwords.UNTIL_SEALED if key not in table),
        analysis_from=tuple(dict.fromkeys(item.strip() for item in analysis_from)),
        analysis_exempt_seats=tuple(dict.fromkeys(item.strip() for item in exempt)),
        research=research_settings,
        reading=reading,
        groups_paused=MappingProxyType(groups_paused),
    )


def load_governor_settings(config: Config) -> GovernorSettings:
    """``[governor]`` (and the lane-to-seat map from ``[seats]``) from ``trefoil.toml``."""
    seats = load_extension_table(config.root, "seats")
    settings = governor_settings_from_table(load_extension_table(config.root, "governor"), config, seats)
    try:
        entropy_set = "check" in load_extension_table(config.root, "entropy")
    except ConfigError:  # a broken [entropy] table must not stop the governor; wiring says why
        entropy_set = False
    if not entropy_set:  # the entropy check holds by default too, and the governor runs it (D74)
        settings = replace(settings, unset_holds=settings.unset_holds | {ownerwords.ENTROPY_CHECK})
    return settings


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
    config_notes: tuple[str, ...] = ()  # what the [governor.infer] rules that match say about the config, not the task (D48)
    effort_source: str = ""  # file (EFFORT.txt) | card (front matter) | planner | "" (none)
    brief: str = ""  # the brief file's text (a bounded prefix), front matter included
    brief_file: str = ""  # its name in the task folder
    card: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))  # the brief's front matter
    problem: str = ""  # why the governor cannot judge the task (its folder is missing or unreadable); it is held
    after: tuple[str, ...] = ()  # tasks it waits for (ids as "12", or card ids, labels, folder names): AFTER.txt or card
    card_id: str = ""  # the card's `id` in its front matter

    @property
    def demands(self) -> Demands:
        return parse_resources(self.resources)[0]


def find_folder(task: ExternalTask, pattern: str = DEFAULT_FOLDER_PATTERN) -> Path | None:
    """The task folder named in the command (the first capture group that matched),
    relative to the task's working directory."""
    for command in (task.original_command, task.command):
        match = re.search(pattern, command or "")
        found = next((group for group in match.groups() if group), None) if match else None
        if found:
            raw = found.strip().strip("\"'")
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
    effort_line = resources_lines = after_text = None
    brief_name, brief_text = "", ""
    problem = ""
    if folder is None:
        notes.append("no task folder in the command")
    elif not _is_dir(folder):
        notes.append(f"task folder {folder} does not exist")
        problem = (f"task folder {folder} named in the command does not exist, so its brief, effort and resources "
                   f"cannot be read")
    else:
        effort_line = _first_line(_read_text(folder / EFFORT_FILE, notes))
        resources_lines = _lines(_read_text(folder / RESOURCES_FILE, notes))
        after_text = _read_text(folder / ordering.AFTER_FILE, notes)
        for name in settings.brief_files:
            text = _read_text(folder / name, notes)
            if text is not None:
                brief_name, brief_text = name, text
                break
    front = _front_matter(brief_text, brief_name, notes)
    task_type = front.get("task_type") if isinstance(front.get("task_type"), str) else "general"

    effort, effort_reason, effort_source = _effort(
        effort_line, front, brief_name, brief_text, task_type, lane, effort_tier if lane is not None else None, notes,
        priority=task.priority, critical=front.get("critical") is True,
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
        entries, source = [item for rule in matching for item in rule.resources], INFER_SOURCE
    config_notes: list[str] = []
    resources = _normalized(entries, source, config_notes if source == INFER_SOURCE else notes)

    tags: list[str] = []
    category = front.get("category")
    if isinstance(category, str) and category.strip():
        tags.append(category.strip())
    if isinstance(front.get("tags"), list):
        tags.extend(str(tag).strip() for tag in front["tags"] if str(tag).strip())
    for rule in matching:
        tags.extend(rule.tags)

    if after_text is not None:
        after = ordering.parse_after(ordering.after_lines(after_text), ordering.AFTER_FILE, notes)
    elif "after" in front:
        raw_after = front["after"] if isinstance(front["after"], list) else [front["after"]]
        after = ordering.parse_after(raw_after, f"{brief_name} front matter", notes)
    else:
        after = ()
    card_id = front.get("id") if isinstance(front.get("id"), (str, int)) and not isinstance(front.get("id"), bool) else ""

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
        config_notes=tuple(config_notes),
        effort_source=effort_source,
        brief=brief_text,
        brief_file=brief_name,
        card=MappingProxyType(dict(front)),
        problem=problem,
        after=after,
        card_id=str(card_id).strip(),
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
    *,
    priority: int = 0,
    critical: bool = False,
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
            if _takes_keyword(effort_tier, "priority"):
                choice = effort_tier(brief_text, task_type, lane or "", priority=priority, critical=critical)
            else:
                choice = effort_tier(brief_text, task_type, lane or "")
            chosen, reasons = (choice.effort, choice.reasons) if hasattr(choice, "effort") else choice
        except Exception as exc:  # a planner failure must not stop the governor
            notes.append(f"effort planner failed: {exc}")
        else:
            if chosen in EFFORTS:
                return chosen, "; ".join(reasons) or "chosen by the effort planner", "planner"
            notes.append(f"effort planner chose {chosen!r}, not one of: {', '.join(EFFORTS)}")
    return None, f"no {EFFORT_FILE}, no effort in the card and no planner choice", ""


INFER_SOURCE = "[governor.infer]"  # resources that come from the config's rules, not from the task's own files


def _normalized(entries: Iterable[Any], source: str, notes: list[str]) -> tuple[str, ...]:
    """Resource entries in ``kind:value`` form, each once. An amount (``ram_mb``, ``vram_mb``)
    given more than once, by two ``[governor.infer]`` rules for example, takes the larger
    value: the conservative reading of what the task needs."""
    result: list[str] = []
    seen: set[str] = set()
    amounts: dict[str, list[tuple[float, str]]] = {}
    for item in entries:
        try:
            kind, value = parse_resource(item)
        except ValueError as exc:
            notes.append(f"{source}: {exc}")
            continue
        if kind in ("ram_mb", "vram_mb"):
            if kind not in amounts:
                result.append(kind)  # its place in the list; the value is chosen below
            amounts.setdefault(kind, []).append((float(value), value))
            continue
        key = f"{kind}:{value}"
        if key not in seen:
            seen.add(key)
            result.append(key)
    for kind, values in amounts.items():
        larger = max(values)[1]
        result[result.index(kind)] = f"{kind}:{larger}"
        if len({amount for amount, _ in values}) > 1:
            notes.append(f"{source}: {kind} is given more than once ({', '.join(text for _, text in values)}); "
                         f"the larger value, {larger}, is used (conservative)")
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
    except Exception as exc:  # noqa: BLE001 - YAMLError, and ValueError for a date such as 2026-02-30
        first = (str(exc).splitlines() or [type(exc).__name__])[0]
        notes.append(f"front matter of {name} is not valid YAML: {first}")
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
    def add_stashed(self, command: str, group: str, label: str, *, working_directory: str,
                    delay_seconds: int | None = None) -> int: ...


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
    effort: str = ""  # the task's tier, when known; the release-time effort streak reads it from the log

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task_id,
            "decision": self.action,
            "lane": self.lane,
            "status": self.status,
            "via": self.via,
            "reasons": list(self.reasons),
            "notes": list(self.notes),
            **({"effort": self.effort} if self.effort else {}),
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
    reroute_lane: str = ""  # [routing] reroute = "copy": the lane one stashed copy goes to (D50)
    off_request: str = ""  # why the result does not meet the owner's request; its dependents stay held (D49)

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
            **({"reroute_lane": self.reroute_lane} if self.reroute_lane else {}),
            **({"off_request": self.off_request} if self.off_request else {}),
        }


# (task, its profile, mode, now) -> what to record for a finished task; see wiring.FinishedTasks
OutcomeHook = Callable[[ExternalTask, "TaskProfile", str, datetime], "Outcome | None"]
LaneHoldSink = Callable[[str, datetime], None]  # persists a lane hold (run mode), e.g. JobQueue.hold_lane


@dataclass(frozen=True)
class ScaleChange:
    """A lane cap set by its ``[lanes.X.scale]`` bands, with the averaged reading behind it."""

    lane: str
    previous: int | None  # None: the first cap this governor set for the lane
    cap: int
    max_parallel: int
    why: str
    readings: Mapping[str, float | None]
    average_ticks: int = 1  # how many readings (one per tick) the average was taken over
    average_span_s: float = 0.0  # from the oldest of those readings to this one
    raise_after_s: float | None = None  # for a raise: how long the higher cap was asked for first

    def window(self) -> str:
        span = f", {self.average_span_s:.0f} s" if self.average_span_s else ""
        return f"average of the last {self.average_ticks} reading{'s' if self.average_ticks != 1 else ''}{span}"

    def describe(self) -> str:
        start = "starts at" if self.previous is None else f"{self.previous} ->"
        return f"lane {self.lane} cap {start} {self.cap} (max_parallel {self.max_parallel}): {self.why} ({self.window()})"

    def to_dict(self) -> dict[str, Any]:
        row = {"lane": self.lane, "previous": self.previous, "cap": self.cap, "max_parallel": self.max_parallel,
               "why": self.why, **{key: (round(value) if value is not None else None) for key, value in self.readings.items()},
               "average_ticks": self.average_ticks, "average_span_s": round(self.average_span_s)}
        if self.raise_after_s is not None:
            row["raise_after_s"] = round(self.raise_after_s)
        return row


@dataclass(frozen=True)
class TickResult:
    mode: str
    at: datetime
    decisions: tuple[Decision, ...] = ()
    actions_taken: tuple[str, ...] = ()  # queue commands that succeeded, e.g. "enqueue 12", "parallel agents 3"
    errors: tuple[str, ...] = ()  # the queue or the hardware could not be read, or a command failed
    notes: tuple[str, ...] = ()
    outcomes: tuple[Outcome, ...] = ()  # finished tasks seen for the first time
    config_notes: tuple[str, ...] = ()  # every note about the config that holds at this tick (D48)
    config_notes_new: tuple[str, ...] = ()  # those not said yet since the config was loaded, or since its file changed
    idle: tuple[report.IdleEvent, ...] = ()
    reading: HardwareReading | None = None  # the hardware reading this tick decided on
    owed: tuple[debt.DebtItem, ...] = ()  # finished tasks that became acceptance debt this tick ([report] debt_minutes)
    scale_changes: tuple[ScaleChange, ...] = ()  # lane caps that [lanes.X.scale] changed this tick
    started_unreleased: tuple[unreleased.Unreleased, ...] = ()  # run mode: tasks first seen started without a governor release
    disk_sizes: tuple[diskwatch.Sample, ...] = ()  # running task folders measured this tick (not every tick)
    disk_warnings: tuple[diskwatch.Growth, ...] = ()  # folders that began to grow faster than the warning
    pauses: tuple[pausewatch.Pause, ...] = ()  # governed tasks first seen paused, or seen running again (D76)
    restart_hazards: tuple[groupwatch.Hazard, ...] = ()  # queued tasks above the lane cap behind a high parallel (#44)
    hazard_rows: tuple[Mapping[str, Any], ...] = ()  # restart_hazard rows to log: hazards that began, changed or ended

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
        hold_deadlines: Callable[[], Mapping[str, datetime]] | None = None,
        record: bool = True,
        order: CandidateOrder | None = None,
        model_for: ModelFor | None = None,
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
        self._resumed: dict[str, str] | None = None  # paused_by_governor ids resumed once (persisted), -> start time
        self._state_errors: list[str] = []  # unreadable state files, reported with the next tick's errors
        self._left_alone_noted: tuple[int, ...] = ()  # paused tasks last named in a tick note as left alone
        self._released: dict[int, datetime] = {}  # task id -> when this governor released it (run mode)
        self._parallel_applied = False
        self._last_logged: dict[int, tuple[Any, ...]] = {}
        self._last_reading: dict[str, dict[str, Any]] = {}  # mode -> the last reading row written
        self._running_profiles: dict[tuple[int, Any], TaskProfile] = {}
        self.outcome_hook = outcome_hook
        self.hold_lane = hold_lane
        self.hold_deadlines = hold_deadlines
        self.record = record  # False: nothing is written (decision log, seen list, holds); for `gov explain`
        self.order = order
        self.model_for = model_for
        self.seen_path = self.log_path.parent / SEEN_FILE
        self.shadow_seen_path = self.log_path.parent / SHADOW_SEEN_FILE
        self.resumed_path = self.log_path.parent / RESUMED_FILE
        self.succeeded_path = self.log_path.parent / SUCCEEDED_FILE
        self._succeeded: dict[str, str] | None = None  # task id -> end time of tasks seen ending with success
        self.off_request_path = self.log_path.parent / OFF_REQUEST_FILE
        self._off_request: dict[str, dict[str, str]] | None = None  # task id -> {end, why, at}
        self.research_path = self.log_path.parent / research.STATE_FILE
        self._research_state: dict[str, dict[str, Any]] | None = None  # task folder -> its research record (D51)
        self.scale_path = self.log_path.parent / SCALE_FILE
        self._scale_caps: dict[str, dict[str, int]] | None = None  # mode -> lane -> current scaled cap
        self.scale_mode: str | None = None  # read and keep the scaled caps of this mode instead (gov explain)
        self._memory: deque[dict[str, Any]] = deque(maxlen=config.hardware.cpu_samples)  # with "at": the time read
        self._raise_since: dict[str, dict[str, datetime]] = {}  # mode -> lane -> since when a higher cap is asked for
        self._scale_set: dict[str, int] = {}  # group -> the parallel the scaling last set (run mode)
        self._scale_owner: dict[str, int] = {}  # group -> its parallel before the scaling first lowered it (0 = unlimited)
        self._seen: dict[str, dict[str, str]] = {}  # mode -> task id -> end time of finished tasks already handled
        self._lane_holds: dict[str, tuple[datetime, str]] = {}  # lane -> (until, why), from finished tasks
        self._holds_restored = False
        self.report_settings = report.load_settings(config.root)
        self._watchdogs = {mode: report.IdleWatchdog(self.report_settings.idle_minutes) for mode in MODES}
        self._debt_noted: dict[str, set[tuple[int, str]]] = {}  # mode -> debt items already reported in their episode
        self._submitted_lanes: set[str] = set()  # copies not yet in the current snapshot
        self.commit_percent: Callable[[], float | None] | None = None  # for the danger lines; None: read the machine
        self._order_problem: str | None = None  # the order-file note of the current episode (said once)
        self._order_unread: tuple[str, ...] = ()  # the order file's unread keys already named (D75)
        self._danger_noted = False  # the idle-versus-danger note of the current danger episode was written
        self._release_log: unreleased.ReleaseLog | None = None  # run-mode releases in the decision log, read once
        self._released_ever: set[int] = set()  # tasks this governor released (run mode), kept after they start
        self._unreleased_noted: set[int] = set()  # tasks already named as started without a release
        self._gpu_noted: tuple[str, ...] = ()  # the gpu-heavy slot notes last written (said again when they change)
        self.measure_folder = diskwatch.measure  # (folder, entries) -> (MB, complete); reads only
        self._disk_history: list[tuple[datetime, diskwatch.Sample]] | None = None  # None: not read from the log yet
        self._disk_sampled: datetime | None = None
        self._disk_warned: dict[str, set[tuple[int, str]]] = {}  # mode -> folders named in the current episode
        # paused / resumed sightings of governed tasks; open pauses are read back from the log once per mode (D76)
        self.pauses = pausewatch.PauseWatch(lambda: _tail_records(self.log_path, HOLDS_READ_LIMIT) if self.record else [])
        self.config_said = confignotes.Said(config.source or config.root / CONFIG_FILE)  # config notes, once per load
        self._config_logged: dict[str, tuple[str, ...]] = {}  # mode -> the notes of the newest config_notes row
        self._hazards_said: dict[str, dict[str, tuple[str, int, int]]] = {}  # mode -> group -> restart hazard said
        self.tasks: tuple[ExternalTask, ...] = ()  # what the last tick read
        self.queue_groups: Mapping[str, GroupState] = MappingProxyType({})  # the groups the last tick read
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
            tasks, groups = self._read_queue()
        except Exception as exc:  # nothing is released when the queue cannot be read
            result = TickResult(mode, now, errors=(f"cannot read the queue: {exc}",))
            self._log_tick(result, {})
            return result
        self.tasks = tuple(tasks)
        self.queue_groups = MappingProxyType(groups)  # after this tick's parallel calls, as it decides with them
        config_notes: list[str] = []  # about the config, not this tick: said once per config load (D48)
        if not self.settings.groups:
            config_notes.append("no governed groups: set [governor.groups] to map queue groups to lanes")
        if mode == RUN and not self._parallel_applied:
            self._apply_parallel(groups, actions, errors, notes)
        else:
            config_notes.extend(self._parallel_drift(groups))
        reading = self._read_hardware(errors)
        scale_changes, scale_caps = self._scale(mode, reading, now)
        if mode == RUN:
            self._apply_scale(scale_caps, groups, actions, errors, notes)
        locks = read_locks(self.lock_specs, now, self._pid_alive, self._local_tz)
        self._restore_holds(mode, now, errors)
        started_unreleased = self._started_unreleased(tasks, now) if mode == RUN and self.record else ()
        notes.extend(item.describe() for item in started_unreleased)

        by_id = {task.id: task for task in tasks}
        profiles = {task.id: self._safe_profile(task) for task in tasks if task.status not in (DONE,)}
        config_notes.extend(note for found in profiles.values() if found.lane for note in found.config_notes)
        config_notes.extend(self._until_sealed_notes(profiles))
        self._forget_started(by_id, now)
        self._submitted_lanes.clear()
        outcomes = self._finished(tasks, mode, now, errors, actions, groups)
        self._note_succeeded(tasks)
        notes.extend(self._recheck_off_request(tasks, mode))
        tick = _TickState(self, now, by_id, profiles, groups)
        notes.extend(self._gpu_slot_notes(tick))
        disk_sizes = self._disk_sample(tasks, profiles, now)
        pauses = self.pauses.observe(tasks, self.settings.groups, now, mode)
        tick.growers = self._disk_growers(tasks, now)
        tick.order = self._ordering(tasks, profiles, notes)
        tick.scale_caps = scale_caps
        shared = (tuple(tasks), MappingProxyType(dict(locks)), MappingProxyType(dict(groups)), MappingProxyType(profiles),
                  tuple(task.id for task in tasks if task.status == RUNNING))

        def snapshot() -> GovernorSnapshot:
            """What the guards see for the next candidate: the tasks released earlier in this
            pass (on any lane) count as starting, so concurrency guards see them too."""
            all_tasks, lock_view, group_view, profile_view, running = shared
            return GovernorSnapshot(
                now=now, mode=mode, hardware=reading, locks=lock_view, tasks=all_tasks, groups=group_view,
                profiles=profile_view, running=running,
                starting=tuple(dict.fromkeys([*self._released, *tick.started_ids])), warming=tuple(tick.warming_ids),
                lane_running=MappingProxyType(dict(tick.lane_counts())),
            )

        self.last_snapshot = snapshot()
        self.last_profiles = MappingProxyType(profiles)

        governed = [task for task in tasks if self.settings.groups.get(task.group) and task.id not in self._released]
        left_alone = [task for task in governed if task.status == PAUSED and not self._may_resume(task)]
        notes.extend(self._left_alone_note(left_alone))
        candidates = self._ordered(
            [task for task in governed
             if task.status in (STASHED, QUEUED) or (task.status == PAUSED and self._may_resume(task))],
            profiles, now, notes, tick.order.positions,
        )
        # a paused task the governor may resume goes before any new release: it was admitted already
        candidates = [task for task in candidates if task.status == PAUSED] + [
            task for task in candidates if task.status != PAUSED]
        for task in candidates:
            if task.status == PAUSED:
                tick.waiting_resume.setdefault(profiles[task.id].lane or "", []).append(task.id)
        tick.research = self._research(candidates, profiles, by_id, groups, mode, now, actions, errors, notes)
        decisions: list[Decision] = []
        taken: dict[int, bool] = {}
        for task in candidates:
            decision = self._assess(task, profiles[task.id], tick, snapshot(), reading, locks)
            done = False
            fresh = task.status != PAUSED  # a resumed task keeps the tier it started with: no effort file for it
            if fresh and decision.action == RELEASE and mode == RUN:
                decision = self._write_effort(decision, profiles[task.id])
                if decision.action != RELEASE:
                    tick.released_lanes.pop(decision.lane or "", None)
            elif fresh and decision.action == RELEASE and profiles[task.id].effort_source == "planner" and self.settings.write_effort:
                decision = replace(decision, notes=decision.notes + (f"shadow mode: {EFFORT_FILE} is not written",))
            if decision.action == RELEASE:
                if mode == RUN:
                    done = self._call(decision.via, task.id, actions, errors)
                    if done:
                        self._released[task.id] = now
                        self._released_ever.add(task.id)
                        if task.status == PAUSED:
                            self._mark_resumed(task)
                    else:
                        decision = replace(decision, notes=decision.notes + (f"{decision.via} {task.id} failed",))
                if task.status == PAUSED and (mode != RUN or done):
                    tick.resumed(task.id, decision.lane or "")
                tick.add_started(task)
            elif mode == RUN and task.status == QUEUED and self.settings.stash_held_queued:
                # held or refused: a queued task left as it is would be started by the queue's own
                # scheduler at the next free slot, past every check (GOVERNOR.md 8.3: it stays stashed)
                done = self._call("stash", task.id, actions, errors)
                decision = replace(decision, via="stash" if done else "")
            decisions.append(decision)
            taken[task.id] = done
        hazards, hazard_rows = self._restart_hazards(tasks, groups, decisions, taken, mode, now, notes)
        errors.extend(self._state_errors)
        self._state_errors.clear()
        idle = self._idle_events(tick, mode, reading, notes) if self.record else ()
        owed = self._debt_events(tasks, mode, now) if self.record else ()
        if self.config_said.refresh():  # the notes describe the loaded config, not the file as it is now
            config_notes.insert(0, confignotes.changed_note(CONFIG_FILE))
        config_new = self.config_said.fresh(mode, config_notes)
        result = TickResult(mode, now, tuple(decisions), tuple(actions), tuple(errors), tuple(notes), tuple(outcomes),
                            idle=idle, reading=reading, scale_changes=tuple(scale_changes),
                            started_unreleased=tuple(started_unreleased), owed=owed, disk_sizes=disk_sizes,
                            disk_warnings=self._disk_warnings(tick.growers, mode), pauses=pauses,
                            config_notes=tuple(dict.fromkeys(config_notes)), config_notes_new=config_new,
                            restart_hazards=hazards, hazard_rows=hazard_rows)
        self._log_tick(result, taken, by_id)
        return result

    def _read_queue(self) -> tuple[list[ExternalTask], dict[str, GroupState]]:
        """Tasks and groups from one ``pueue status --json`` (``read``): two calls would cost the
        parse twice and could see the queue at two moments. A client with only ``status`` and
        ``groups`` (a test's fake) is asked for each."""
        read = getattr(self.client, "read", None)
        if callable(read):
            tasks, groups = read()
            return list(tasks), dict(groups)
        return list(self.client.status()), dict(self.client.groups())

    def _until_sealed_notes(self, profiles: Mapping[int, TaskProfile]) -> list[str]:
        """The checks that hold only briefs whose owner request is sealed, because trefoil.toml
        leaves their key unset (D74). A config note, once a governed brief carries an owner
        request: said once per config load, and once more when the first seal changes it."""
        if not self.settings.unset_holds or not any(
                found.lane and found.brief and ownerwords.check(found.brief, found.card, ()).status != "none"
                for found in profiles.values()):
            return []
        seals, _ = ownerwords.load_seals(self.config.state_dir)
        note = ownerwords.until_sealed_note(self.settings.unset_holds, bool(seals))
        return [note] if note else []

    def _restart_hazards(self, tasks: Sequence[ExternalTask], groups: Mapping[str, GroupState],
                         decisions: Sequence[Decision], taken: Mapping[int, bool], mode: str, now: datetime,
                         notes: list[str]) -> tuple[tuple[groupwatch.Hazard, ...], tuple[dict[str, Any], ...]]:
        """Queued tasks above the lane cap behind a group parallel above it (issue 44), as the
        queue stands after this tick's own calls. Said once per change, not on every tick: one
        tick note and one ``restart_hazard`` row when a hazard starts or its parallel or cap
        changes, and one when it ends. A restarted governor reads the log and does not repeat
        it. Only a warning: nothing is stashed, paused or started for it."""
        queued = {task.id for task in tasks if task.status == QUEUED}
        for decision in decisions:
            if not taken.get(decision.task_id):
                continue
            if decision.via == "stash":
                queued.discard(decision.task_id)
            elif decision.action == RELEASE and decision.via == "enqueue":
                queued.add(decision.task_id)
        hazards = groupwatch.restart_hazards(tasks, groups, self.settings.groups, self.config, queued=queued)
        if mode not in self._hazards_said:
            said: dict[str, tuple[str, int, int]] = {}
            if self.record:
                for group, row in groupwatch.newest_rows(_tail_records(self.log_path, HOLDS_READ_LIMIT), mode).items():
                    key = groupwatch.row_key(row)
                    if key is not None:
                        said[group] = key
            self._hazards_said[mode] = said
        said = self._hazards_said[mode]
        at = to_iso(now)
        rows: list[dict[str, Any]] = []
        current = {hazard.group: hazard for hazard in hazards}
        for hazard in hazards:
            if said.get(hazard.group) == hazard.key:
                continue
            said[hazard.group] = hazard.key
            notes.append(f"{hazard.describe()}; fix: {hazard.fix()}")
            rows.append({"at": at, "mode": mode, "event": groupwatch.EVENT, **hazard.to_dict(), "cleared": False})
        for group in [name for name in said if name not in current]:
            del said[group]
            text = (f"restart hazard gone: group {group} no longer has more queued tasks than its lane cap behind a "
                    f"parallel above it")
            notes.append(text)
            rows.append({"at": at, "mode": mode, "event": groupwatch.EVENT, "group": group,
                         "lane": self.settings.groups.get(group), "message": text, "cleared": True})
        return hazards, tuple(rows)

    def _started_unreleased(self, tasks: Sequence[ExternalTask], now: datetime) -> list[unreleased.Unreleased]:
        """Run mode: tasks of governed groups that started since the governor first ran in run
        mode and that it never released (added without ``--stashed``, or started by hand). Each
        is named once, also across restarts: the decision log keeps an ``unreleased`` row. The
        governor only says so. It never stops, pauses or stashes a task that runs."""
        if self._release_log is None:
            log = unreleased.read_release_log(_tail_records(self.log_path, HOLDS_READ_LIMIT))
            # no run-mode row yet: governing starts now, and what already runs was never ours to release
            self._release_log = log if log.since is not None else replace(log, since=now)
            self._unreleased_noted.update(log.noted)
        found = []
        for task in tasks:
            lane = self.settings.groups.get(task.group)
            if not lane or task.start is None or task.id in self._unreleased_noted:
                continue
            logged = self._last_logged.get(task.id)
            last = (logged[1], logged[2]) if logged and logged[0] == RUN and logged[1] != RELEASE else None
            item = unreleased.judge(task, lane, self._release_log, released=self._released_ever, last=last)
            if item is not None:
                self._unreleased_noted.add(task.id)
                found.append(item)
        return found

    # -- the gpu-heavy slot by use, and disk growth per task (GOVERNOR.md 3.1, 3.2) ------

    def gpu_slot_unused(self, task: ExternalTask, task_profile: TaskProfile | None, now: datetime) -> tuple[bool, str]:
        """``(True, why)`` when a running task's ``slot:gpu-heavy`` claim is not counted: it declared
        a ``gpu_lock`` file (card, else lane), has run past the warm-up, and the file is clearly
        absent. ``(False, why)`` keeps the claim; ``why`` is empty unless the check was unsure."""
        if task.status != RUNNING or task_profile is None:
            return False, ""
        lane = self.config.lane(task_profile.lane or "")
        path, source = gpuslot.lock_file(task_profile.card, lane.gpu_lock if lane else "", task.path, self.config.root)
        if path is None:
            return False, f"task {task.id} keeps its {GPU_SLOT} slot: {source}" if source else ""
        if task.start is None or now - task.start < self.warmup:
            return False, ""  # it may not have opened the GPU yet
        unused, unsure = gpuslot.unused(path)
        if unused:
            return True, (f"task {task.id} is not counted in the {GPU_SLOT} slot: its gpu_lock file "
                          f"{diskwatch.shown(path, self.config.root)} (from {source}) is absent")
        return False, f"task {task.id} keeps its {GPU_SLOT} slot: {unsure}" if unsure else ""

    def _gpu_slot_notes(self, tick: _TickState) -> list[str]:
        """The slot notes of this tick, written when they change, not on every tick."""
        current = tuple(tick.gpu_notes)
        if current == self._gpu_noted:
            return []
        self._gpu_noted = current
        return list(current)

    def _disk_sample(self, tasks: Sequence[ExternalTask], profiles: Mapping[int, TaskProfile],
                     now: datetime) -> tuple[diskwatch.Sample, ...]:
        """Measure every running task's folder, at most once per ``disk_sample_minutes``."""
        settings = self.settings.disk
        if not settings.enabled:
            return ()
        history = self._disk_rows()
        if self._disk_sampled is not None and now - self._disk_sampled < timedelta(minutes=settings.sample_minutes):
            return ()
        self._disk_sampled = now
        samples = []
        for task in tasks:
            task_profile = profiles.get(task.id)
            if task.status != RUNNING or task_profile is None or task_profile.folder is None:
                continue
            try:
                size, complete = self.measure_folder(task_profile.folder, settings.entries)
            except OSError:
                continue
            samples.append(diskwatch.Sample(
                task=task.id, start=to_iso(task.start) if task.start else "",
                folder=diskwatch.shown(task_profile.folder, self.config.root), mb=size, complete=complete,
                label=task.label or "", lane=task_profile.lane or ""))
        history.extend((now, sample) for sample in samples)
        oldest = now - timedelta(minutes=diskwatch.window_minutes(settings.sample_minutes))
        history[:] = [(at, sample) for at, sample in history if at >= oldest]
        return tuple(samples)

    def _disk_rows(self) -> list[tuple[datetime, diskwatch.Sample]]:
        """The sizes measured so far; the first call reads them back from the decision log, so a
        restarted governor still knows how fast a folder grew."""
        if self._disk_history is None:
            rows = _tail_records(self.log_path, HOLDS_READ_LIMIT)  # read also for `gov explain`, which writes nothing
            self._disk_history = diskwatch.samples_from_rows(rows)
            if self._disk_history:
                self._disk_sampled = self._disk_history[-1][0]
            for row in rows:
                if row.get("event") == DISK_WARN_EVENT and isinstance(row.get("task"), int):
                    self._disk_warned.setdefault(str(row.get("mode")), set()).add((row["task"], str(row.get("folder") or "")))
        return self._disk_history

    def _disk_growers(self, tasks: Sequence[ExternalTask], now: datetime) -> tuple[diskwatch.Growth, ...]:
        settings = self.settings.disk
        if not settings.enabled:
            return ()
        running = {task.id: to_iso(task.start) if task.start else "" for task in tasks if task.status == RUNNING}
        return tuple(diskwatch.growth(self._disk_rows(), running, now, diskwatch.window_minutes(settings.sample_minutes)))

    def _disk_warnings(self, growers: Sequence[diskwatch.Growth], mode: str) -> tuple[diskwatch.Growth, ...]:
        """Folders growing faster than ``disk_warn_gb_per_hour``, each named once per episode:
        again only after it dropped below the warning (or its task ended) and crossed it again."""
        limit = self.settings.disk.warn_gb_per_hour
        if limit <= 0 or not self.record:
            return ()
        over = {item.key: item for item in growers if item.gb_per_hour >= limit}
        warned = self._disk_warned.setdefault(mode, set())
        warned &= set(over)
        fresh = tuple(item for key, item in over.items() if key not in warned)
        warned.update(over)
        return fresh

    def _idle_events(self, tick: _TickState, mode: str, reading: HardwareReading | None = None,
                     notes: list[str] | None = None) -> tuple[report.IdleEvent, ...]:
        """Time continuous spare capacity, including a free slot on a partly busy lane.

        A lane at its scaled cap (``[lanes.X.scale]``) has no free slot. While a memory danger
        line of ``[report]`` is crossed no lane counts as idle: an idle report asks the owner to
        refill the queue, and the danger alert says memory is short, so the alert wins and the
        idle episode starts over once the danger has passed."""
        mapping = self.settings.groups
        crossed = self._danger_lines(reading)
        if crossed:
            self._watchdogs[mode].check([], tick.now)  # every idle episode ends here
            if notes is not None and not self._danger_noted:  # said once per danger episode
                notes.append(f"no lane is reported idle while a memory danger line is crossed ({crossed[0]})")
            self._danger_noted = True
            return ()
        self._danger_noted = False
        waiting = {mapping[t.group] for t in tick.by_id.values()
                   if t.group in mapping and t.status not in (RUNNING, DONE)}
        # a paused group set to "force-start" still takes releases, so it can have a free slot too
        available = {lane for group, lane in mapping.items()
                     if (state := tick.groups.get(group))
                     and (state.status == RUNNING or self.settings.force_starts(group, state))
                     and (not state.parallel or tick.group_count(group) < state.parallel)}
        quota = self.quota_states(tick.now)
        candidates = []
        for name in sorted(available - waiting - self._submitted_lanes):
            # Reuse lane and shared-account limits. There is no job to reserve yet.
            slot = JobView("", name, "light", "normal", 0)
            if cap_reasons(slot, tick.views, self.config, tick.now, tick.finished_runs):
                continue
            if self._hold_reason(name, tick.now):
                continue
            scaled = tick.scale_caps.get(name)
            if scaled is not None and tick.lane_counts().get(name, 0) >= scaled:
                continue  # the lane's scaled cap is reached: no free slot to refill
            window = quota.get(name)
            if window and window.remaining_minutes <= 0:
                continue
            left = 100 * window.remaining_minutes / window.budget_minutes if window else None
            # Last completion may predate a long hold or backlog. Start the timer
            # only when we first observe all idle conditions together.
            candidates.append(report.IdleLane(name, None, None, left, 0))
        return self._watchdogs[mode].check(candidates, tick.now)

    def debt_items(self, tasks: Sequence[ExternalTask], now: datetime) -> list[debt.DebtItem]:
        """Finished tasks of governed groups nobody has accepted (``trefoil.debt``): no review
        marker in the task folder and no accepting outcome row. Reads only."""
        settings = self.report_settings.debt
        if not settings.enabled:
            return []
        pattern = self.settings.folder_pattern
        finished = [task for task in tasks if task.status == DONE and task.group in self.settings.groups]
        accepted = debt.accepted_rows(_tail_records(self.log_path, HOLDS_READ_LIMIT)) if finished else {}
        return debt.unaccepted(finished, self.settings.groups, now, settings, accepted=accepted,
                               folder_of=lambda task: find_folder(task, pattern), show=self._shown_folder)

    def _shown_folder(self, folder: Path) -> str:
        try:
            return folder.resolve().relative_to(self.config.root.resolve()).as_posix()
        except (ValueError, OSError):
            return folder.as_posix()

    def _debt_events(self, tasks: Sequence[ExternalTask], mode: str, now: datetime) -> tuple[debt.DebtItem, ...]:
        """The debt items that are new: one per task per episode. An episode ends when the
        task is accepted or leaves the queue; a restart reads the decision log, so a task it
        already reported is not reported again."""
        if not self.report_settings.debt.enabled:
            return ()
        noted = self._debt_noted.get(mode)
        if noted is None:
            noted = self._debt_noted[mode] = {
                (int(row["task"]), row["end"]) for row in _tail_records(self.log_path, HOLDS_READ_LIMIT)
                if row.get("event") == debt.EVENT and row.get("mode") == mode
                and isinstance(row.get("task"), int) and isinstance(row.get("end"), str)}
        items = self.debt_items(tasks, now)
        noted &= {item.key for item in items}  # accepted or gone: its episode is over
        new = tuple(item for item in items if item.key not in noted)
        noted.update(item.key for item in new)
        return new

    def _danger_lines(self, reading: HardwareReading | None) -> list[str]:
        """The ``[report]`` memory danger lines the reading crosses (``trefoil.danger``); the
        commit charge is read only when its line is set."""
        settings = self.report_settings.danger
        if not settings.enabled:
            return []
        commit = None
        if settings.commit_percent:
            try:
                commit = (self.commit_percent or danger.commit_percent)()
            except Exception:  # noqa: BLE001 - an unreadable commit charge is "not checked", as in the alert
                commit = None
        return danger.crossed(settings, danger.memory_from(reading, commit))

    def _ordered(self, candidates: list[ExternalTask], profiles: Mapping[int, TaskProfile], now: datetime,
                 notes: list[str], positions: Mapping[int, int] | None = None) -> list[ExternalTask]:
        """Candidates by priority, then id; or in the order the ``order`` hook gives (the
        planner's quota-aware order). Ids the hook leaves out keep their place after it.
        Tasks the order file lists come first, in its order (``positions``)."""
        ordered = self._planned(candidates, profiles, now, notes)
        if not positions:
            return ordered
        listed = sorted((task for task in ordered if task.id in positions), key=lambda task: positions[task.id])
        return listed + [task for task in ordered if task.id not in positions]

    def _planned(self, candidates: list[ExternalTask], profiles: Mapping[int, TaskProfile], now: datetime,
                 notes: list[str]) -> list[ExternalTask]:
        default = sorted(candidates, key=lambda task: (-task.priority, task.id))
        if self.order is None or not candidates:
            return default
        try:
            wanted = [int(task_id) for task_id in self.order(default, profiles, now)]
        except Exception as exc:  # noqa: BLE001 - a planner failure must not stop the governor
            notes.append(f"candidate order fell back to priority and id: {exc}")
            return default
        by_id = {task.id: task for task in default}
        ordered = [by_id[task_id] for task_id in dict.fromkeys(wanted) if task_id in by_id]
        return ordered + [task for task in default if task not in ordered]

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
        paused = task.status == PAUSED
        notes = list(task_profile.notes)
        if task_profile.effort_source == "planner" and not paused:
            notes.append(f"effort {task_profile.effort} chosen by the planner: {task_profile.effort_reason}")
        if self.model_for is not None and lane and task_profile.effort:
            try:
                notes.append(f"model: {self.model_for(lane, task_profile.effort)}")
            except Exception as exc:  # noqa: BLE001 - a description, never a reason to stop
                notes.append(f"model could not be resolved: {exc}")
        base = Decision(task.id, SKIP, lane=lane, status=task.status, effort=task_profile.effort or "")
        if task.status == STASHED and task.enqueue_at is not None and task.enqueue_at > tick.now:
            return replace(base, reasons=(
                f"the queue enqueues it by itself at {task.enqueue_at:%Y-%m-%d %H:%M} UTC (delayed when submitted)",
            ), notes=tuple(notes))
        if paused and not self._may_resume(task):
            return replace(base, reasons=(self.left_alone_reason(task),), notes=tuple(notes))
        if task.id in tick.order.positions:
            why = tick.order.why.get(task.id)
            notes.append(f"order position {tick.order.positions[task.id]} of {tick.order.size} ({tick.order.source})"
                         + (f": {why}" if why else ""))
        if task.id in tick.order.file_after and not paused:
            notes.append(f"order file {tick.order.source}: after {', '.join(tick.order.file_after[task.id])} "
                         f"(released only once each of these succeeded)")
        cycle = None if paused else tick.order.cycles.get(task.id)
        if cycle is not None:
            return replace(base, reasons=(
                f"after: cycle {ordering.describe_cycle(cycle)}; none of these is released until an AFTER.txt, a "
                f"card's after list or the order file's after on the cycle changes",), notes=tuple(notes))
        if tick.order.blocked and not paused:
            return replace(base, action=HOLD, reasons=(tick.order.blocked,), notes=tuple(notes))
        held = None if paused else tick.order.held.get(task.id)
        if held is not None:  # the owner holds it back in the order file: nothing else is asked (D75)
            return replace(base, action=HOLD, reasons=(held,), notes=tuple(notes))
        unlisted = None if paused else self._unlisted_reason(task, tick)
        if unlisted is not None:
            return replace(base, action=HOLD, reasons=(unlisted,), notes=tuple(notes))
        if paused:
            # admitted before it was paused: the admission checks (guards, dependencies, the brief)
            # are not run again; only what resuming changes now is checked (caps, hardware, locks)
            if task_profile.problem:
                notes.append(f"{task_profile.problem}; it is resumed on the caps, the hardware and the locks alone")
        elif task_profile.problem:
            return replace(base, action=HOLD, reasons=(task_profile.problem,), notes=tuple(notes))

        guard_holds: list[str] = []
        refusals: list[str] = []
        for action, reason in ([] if paused else self._guards(task, task_profile, snapshot)):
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
        research_hit = tick.research.get(task.id) if not paused else None
        if research_hit is not None and research_hit[0] == "hold":
            # it waits for its research first; the guards run again on the brief that carries it,
            # so a refusal stands then (a running research task in the same folder is one, too)
            notes.extend(f"after the research: {reason}" for reason in refusals)
            return replace(base, action=HOLD, reasons=(research_hit[1], *guard_holds), notes=tuple(notes))
        if refusals:
            return replace(base, reasons=tuple(refusals), notes=tuple(notes))
        if research_hit is not None:
            notes.append(research_hit[1])

        reasons: list[str] = []
        slot_counts: list[str] = []  # the reasons a free lane or group slot would clear
        if reading is None:
            reasons.append("no hardware reading; nothing is released without one")
        group = snapshot.groups.get(task.group)
        force_start = self.settings.force_starts(task.group, group)
        if force_start:
            # the owner keeps the group paused and starts its tasks one by one (issue 47): every
            # other check still applies, and the release is `pueue start <id>` for this task only
            notes.append(f'group {task.group} is paused; groups_paused.{task.group} = "force-start": released task '
                         f"by task with `pueue start {task.id}`, and the group is never resumed")
        elif groupwatch.is_paused(group):
            reasons.append(f"group {task.group} is paused")
        if group is not None and group.parallel:
            in_group = tick.group_count(task.group, except_id=task.id)  # running and starting tasks; paused ones do not run
            if in_group >= group.parallel:
                slot_counts.append(f"group {task.group} runs {in_group} of its {group.parallel} parallel tasks")
        if not paused:
            reasons.extend(tick.dependency_reasons(task))
            reasons.extend(self._after_reasons(task, tick))
        others = tick.views_except(task.id)
        slot_counts.extend(cap_reasons(tick.view(task), others, self.config, tick.now, tick.finished_runs))
        scaled = tick.scale_caps.get(lane)
        lane_config = self.config.lane(lane)
        if scaled is not None and lane_config is not None and lane_config.max_parallel and scaled < lane_config.max_parallel:
            in_lane = sum(other.lane == lane for other in others)
            if in_lane >= scaled:
                slot_counts.append(f"lane {lane} scaled cap {scaled} reached (max_parallel {lane_config.max_parallel}; "
                                   f"[lanes.{lane}.scale] follows free memory)")
        if lane in tick.released_lanes:
            slot_counts.append(f"lane {lane} already released task {tick.released_lanes[lane]} in this pass")
        reasons.extend(slot_counts)
        waiting = [str(other) for other in tick.waiting_resume.get(lane, ()) if other != task.id]
        if not paused and waiting:
            reasons.append(f"lane {lane} resumes paused task{'s' if len(waiting) > 1 else ''} {', '.join(waiting)} "
                           f"before it releases new work")
        if held := self._hold_reason(lane, tick.now):
            reasons.append(held)

        demands = tick.demands(task)
        if paused:
            demands = demands.without_amounts()
            notes.append("paused on the governor's behalf and admitted before, so guards are not run again; it already "
                         "holds its memory, so only caps, slots, locks and hardware limits are checked")
        members: list[str] = []
        if paused:  # only a task paused while it held its lock owns that lock; one that never ran does not
            members = [item for item in (task.label, task_profile.folder.name if task_profile.folder else None) if item]
        fit = check(
            demands, tick.occupying_except(task.id), reading, tick.warming, locks, self.config.thresholds,
            settings=self.resource_settings, members=members, gpu_probe_off=self.config.hardware.gpu_probe == "none",
        )
        reasons.extend(fit.reasons)
        notes.extend(note for note in fit.notes if reading is not None or not note.startswith("hardware"))
        reasons.extend(guard_holds)
        growing = diskwatch.top_reason(tick.growers)
        if growing:  # a hold for disk space also says who is using the disk
            reasons = [f"{reason} ({growing})" if "free disk" in reason else reason for reason in reasons]
        if reasons:
            if paused and any(reason not in slot_counts for reason in reasons):
                # it waits for more than a free slot (a lock, a named slot, the hardware), so a slot
                # freed in its lane would not let it resume: it does not hold new work back meanwhile
                tick.stop_waiting(task.id, lane)
                notes.append("it waits for more than a free lane slot, so new work in its lane may start meanwhile")
            return replace(base, action=HOLD, reasons=tuple(reasons), notes=tuple(notes))
        tick.released_lanes[lane] = task.id
        # in a paused group set to "force-start" a stashed task is started directly: enqueued, it
        # would wait as a queued task behind the paused group for the next restart or resume (#44)
        via = "start" if force_start else _RELEASE_VIA[task.status]
        return replace(base, action=RELEASE, via=via, notes=tuple(notes))

    # -- order file and `after` ----------------------------------------------------

    def _ordering(self, tasks: Sequence[ExternalTask], profiles: Mapping[int, TaskProfile],
                  notes: list[str]) -> _Ordering:
        """This tick's names for tasks, their resolved ``after`` lists (the card's or AFTER.txt, and
        the order file's), cycles, order positions, and the tasks the order file holds (D75)."""
        aliases = ordering.Aliases()
        for task in tasks:
            aliases.add(task.label, task.id)
            folder = find_folder(task, self.settings.folder_pattern)
            if folder is not None:
                aliases.add(folder.name, task.id)
            task_profile = profiles.get(task.id)
            if task_profile is not None:
                aliases.add(task_profile.card_id, task.id)
        ids = [task.id for task in tasks]
        result = _Ordering()
        file_after: dict[int, list[str]] = {}
        order_file = self._read_order_file(result, notes)
        if order_file is not None:
            ambiguous: set[str] = set()

            def queued(entry: str) -> int | None:
                dep, problem = aliases.resolve(entry, ids)
                if dep is None or dep not in ids:
                    if problem and "more than one" in problem and entry not in ambiguous:
                        ambiguous.add(entry)
                        notes.append(f"order file: {problem}")
                    return None  # a task that is gone, or a card that is not queued yet
                return dep

            position = 0
            for entry in order_file.entries:
                dep = queued(entry)
                if dep is not None and dep not in result.positions:
                    position += 1
                    result.positions[dep] = position
            result.size = len(order_file.entries)
            for entry, why in order_file.why.items():
                if (dep := queued(entry)) is not None:
                    result.why.setdefault(dep, why)
            for entry, waits in order_file.after.items():
                if (dep := queued(entry)) is not None:
                    file_after.setdefault(dep, []).extend(waits)
            for entry, why in order_file.held.items():
                # a name for more than one task holds each of them: the safer reading of the owner's hold (D43)
                matches = [int(entry)] if entry.isdigit() else sorted(aliases.by_name.get(entry, ()))
                if len(matches) > 1:
                    notes.append(f"order file: held entry '{entry}' names more than one task "
                                 f"({', '.join(f'#{task_id}' for task_id in matches)}); each of them is held")
                for dep in matches:
                    if dep in ids:
                        result.held.setdefault(dep, f"owner held ({result.source}): " + (
                            why or "listed under held in the order file; it is released once it leaves that list"))
        edges: dict[int, list[int]] = {}
        for task in tasks:
            task_profile = profiles.get(task.id)
            if task.status == DONE or task_profile is None:
                continue
            wanted = list(dict.fromkeys([*task_profile.after, *file_after.get(task.id, ())]))
            if not wanted:
                continue
            entries = []
            for entry in wanted:
                dep, problem = aliases.resolve(entry, ids)
                entries.append((entry, dep, problem))
            result.resolved[task.id] = entries
            edges[task.id] = [dep for _, dep, _ in entries if dep is not None]
        result.cycles = ordering.find_cycles(edges)
        result.file_after = {task_id: tuple(dict.fromkeys(waits)) for task_id, waits in file_after.items()}
        return result

    def _read_order_file(self, result: _Ordering, notes: list[str]) -> ordering.OrderFile | None:
        """The order file in use, or None: none is configured or there is none at the path (the
        usual order), or it cannot be used (``result.blocked`` then holds every new release)."""
        if not self.settings.order_file:
            return None
        path = Path(self.settings.order_file)
        path = path if path.is_absolute() else self.config.root / path
        result.source = self.settings.order_file
        try:
            order_file = ordering.read_order_file(path)
        except ordering.OrderMissing as exc:
            # no file at the path: no order file is in use (the owner removes it to lift the order)
            self._order_note(f"{exc}; no order file is in use and the usual order is used", notes)
            self._order_unread = ()
            return None
        except ordering.OrderError as exc:
            # the file is there but cannot be used: its rule is unknown, so nothing new is released
            result.blocked = (f"the order file cannot be used: {exc}; every new release is held until the "
                              f"file is fixed or removed")
            self._order_note(f"{exc}; it exists but cannot be used, so every new release is held until it is "
                             f"fixed or removed (resumes of paused tasks go on)", notes)
            self._order_unread = ()
            return None
        if self._order_problem is not None:
            notes.append(f"order file {self.settings.order_file} can be read again; releases follow it")
            self._order_problem = None
        # keys a JSON order file has that Trefoil does not read: each said once, while the file has it
        notes.extend(f"order file {self.settings.order_file}: {note}"
                     for note in order_file.notes if note not in self._order_unread)
        self._order_unread = order_file.notes
        result.unlisted = order_file.unlisted
        return order_file

    def _order_note(self, text: str, notes: list[str]) -> None:
        """One note per episode: said when the order-file problem starts or changes, not on every tick."""
        if text != self._order_problem:
            notes.append(text)
            self._order_problem = text

    @staticmethod
    def _unlisted_reason(task: ExternalTask, tick: _TickState) -> str | None:
        """Why a candidate the order file does not list is held, or None. A paused task was
        admitted before and is not asked again."""
        order = tick.order
        if not order.unlisted or task.id in order.positions:
            return None
        waiting = sorted((task_id for task_id in order.positions
                          if task_id not in tick.started_ids and task_id not in order.held
                          and (listed := tick.by_id.get(task_id)) is not None and listed.status in (QUEUED, STASHED)),
                         key=lambda task_id: order.positions[task_id])
        if order.unlisted == ordering.UNLISTED_HOLD:
            reason = f"not in the order file ({order.source}); unlisted tasks are held (unlisted = \"hold\")"
            # with nothing listed left to release this holds everything, which is what "hold" asks for
            return reason if waiting else f"{reason}; the order file lists nothing that is queued"
        if not waiting:
            return None
        named = ", ".join(f"#{task_id}" for task_id in waiting[:5]) + (" ..." if len(waiting) > 5 else "")
        return (f"not in the order file ({order.source}); released after every listed task, and {named} "
                f"{'has' if len(waiting) == 1 else 'have'} not started yet (unlisted = \"after\")")

    def _after_reasons(self, task: ExternalTask, tick: _TickState) -> list[str]:
        reasons = []
        succeeded = self._load_succeeded()
        from_file = tick.order.file_after.get(task.id, ())
        why = tick.order.why.get(task.id)
        said = f" (order file {tick.order.source}" + (f": {why})" if why else ")")  # an after the order file gave
        for entry, dep, problem in tick.order.resolved.get(task.id, ()):
            reason = self._after_reason(dep, problem, tick, succeeded)
            if reason is not None:
                reasons.append(reason + said if entry in from_file else reason)
        return reasons

    def _after_reason(self, dep: int | None, problem: str, tick: _TickState, succeeded: Mapping[str, str]) -> str | None:
        """Why one ``after`` entry is not met yet, or None once its task succeeded."""
        if dep is None:
            return f"after: {problem}"
        other = tick.by_id.get(dep)
        off = self.off_request_reason(dep)
        if off is not None and (other is None or (other.status == DONE and other.succeeded)):
            return f"waiting for #{dep}: {off}"
        if other is None:
            if str(dep) in succeeded:
                return None
            return (f"waiting for #{dep}: it is not in the queue and no record shows that it succeeded "
                    f"(take it out of the after list if it is done)")
        if other.status != DONE:
            return f"waiting for #{dep} ({other.describe()})"
        if not other.succeeded:
            return (f"waiting: #{dep} failed ({other.describe()}); it stays held until #{dep} succeeds or "
                    f"leaves its after list")
        return None

    def _load_succeeded(self) -> dict[str, str]:
        if self._succeeded is None:
            data = _read_json(self.succeeded_path)
            raw = data.get("succeeded") if isinstance(data, Mapping) else None
            self._succeeded = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, Mapping) else {}
        return self._succeeded

    def _note_succeeded(self, tasks: Sequence[ExternalTask]) -> None:
        """Remember tasks that ended with success, so an ``after`` on them still holds once the
        queue has cleaned them away. A task id the queue reuses for new work is read live."""
        succeeded = self._load_succeeded()
        changed = False
        for task in tasks:
            key = str(task.id)
            end = to_iso(task.end) if task.end else ""
            if task.succeeded and succeeded.get(key) != end:
                succeeded[key] = end
                changed = True
            elif not task.succeeded and key in succeeded:
                del succeeded[key]  # the id now belongs to other work
                changed = True
        if changed and self.record:
            newest = sorted(succeeded.items(), key=lambda item: item[1])[-SUCCEEDED_KEEP:]
            self._succeeded = dict(newest)
            self._save_json(self.succeeded_path, {"succeeded": self._succeeded})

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

    def _hold_reason(self, lane: str, now: datetime) -> str | None:
        if self.holds is not None:
            try:
                if reason := self.holds(lane, now):
                    return reason
            except Exception as exc:
                return f"quota holds could not be read: {exc}"
        own = self._lane_holds.get(lane)
        return own[1] if own and own[0] > now else None

    def _finished(self, tasks: Sequence[ExternalTask], mode: str, now: datetime, errors: list[str],
                  actions: list[str], groups: Mapping[str, GroupState]) -> list[Outcome]:
        """Hand each finished task of a governed group to ``outcome_hook`` once per mode. On
        the very first run of a mode (no seen list yet) the tasks that are already finished
        are only recorded as seen: old failures must not hold lanes or write proposals now.
        Shadow and run keep separate seen lists, so a shadow process never uses up an outcome
        that run mode still has to act on; lane holds both modes set are restored from the
        decision log when a governor starts (``_restore_holds``)."""
        if not self.record or self.outcome_hook is None:
            return []
        path = self._seen_path(mode)
        first_run = mode not in self._seen and (not path.exists() or _unreadable(path, "seen"))
        if first_run and path.exists():
            # a torn file: as on a first run, tasks already finished are marked seen, never handled again
            errors.append(f"cannot read {path.name}; the tasks finished now are marked as seen without handling them")
        seen = self._load_seen(mode)
        done = {str(task.id): to_iso(task.end) if task.end else "" for task in tasks
                if task.status == DONE and self.settings.groups.get(task.group)}
        outcomes: list[Outcome] = []
        copies: list[tuple[int, ExternalTask, Lane]] = []
        reroutes: list[tuple[int, ExternalTask, str]] = []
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
                outcome = self.outcome_hook(task, self._safe_profile(task), mode, now)
            except Exception as exc:  # one unreadable task must not stop the governor
                errors.append(f"cannot classify finished task {task.id}: {exc}")
                continue
            if outcome is None:
                continue
            outcomes.append(outcome)
            if outcome.off_request:
                self._mark_off_request(task, outcome.off_request, mode, now)
            if outcome.reroute_lane:
                reroutes.append((len(outcomes) - 1, task, outcome.reroute_lane))
            lane = self.config.lane(outcome.lane) if outcome.lane else None
            if (outcome.failure_class == "quota" and lane and lane.requeue_on_quota
                    and not (task.label or "").endswith("-rq")):
                copies.append((len(outcomes) - 1, task, lane))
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
        # Commit the id + finish time before any non-idempotent add. Resolve fallbacks
        # only after ALL holds from this snapshot are known, regardless of task order.
        if changed and not self._save_json(path, {"seen": dict(seen)}) and (copies or reroutes):
            errors.append("cannot save finished task state; no quota or reroute copies submitted")
            self._seen.pop(mode, None)
            return outcomes
        for index, task, lane_name in reroutes:
            outcome = outcomes[index]
            try:
                note = self._reroute_copy(task, lane_name, mode, groups, actions)
            except Exception as exc:
                note = f"cannot add the reroute copy of task {task.id}: {exc}; check the queue before retrying"
                errors.append(note)
            outcomes[index] = replace(outcome, notes=outcome.notes + (note,))
        for index, task, lane in copies:
            outcome = outcomes[index]
            try:
                note = self._quota_copy(task, lane, mode, groups, actions)
            except Exception as exc:
                note = f"cannot re-queue task {task.id}: {exc}; check the queue before retrying"
                errors.append(note)
            outcomes[index] = replace(outcome, notes=outcome.notes + (note,))
        return outcomes

    def _quota_copy(self, task: ExternalTask, lane: Lane, mode: str,
                    groups: Mapping[str, GroupState], actions: list[str]) -> str:
        group = task.group
        now = self._clock()
        until = self._lane_holds.get(lane.name, (now, ""))[0]
        if self.hold_deadlines:
            until = max(until, self.hold_deadlines().get(lane.name, now))
        for name in lane.fallback_lanes:
            target = self.config.lane(name)
            if not target or not target.enabled or self._hold_reason(name, now):
                continue
            match = next((g for g, mapped in self.settings.groups.items()
                          if mapped == name and g in groups and groups[g].status == RUNNING), None)
            if match:
                group, until = match, now
                break
        label = f"{task.label or task.id}-rq"
        # A delayed copy is enqueued by the queue itself at expiry, past the order file and the
        # task's `after` list. Where either applies, the copy is stashed without a delay instead:
        # the lane hold keeps it back until the reset and the governor admits it like any task.
        ordered = bool(self.settings.order_file) or bool(self._safe_profile(task).after)
        if until > now and ordered:
            when = f"stashed until the governor admits it after {to_iso(until)} (an order file or an after list applies)"
            until = now
        else:
            when = f"after {to_iso(until)}" if until > now else "without delay"
        plan = f"task {task.id} as {label} in group {group} {when}"
        if mode == SHADOW:
            return f"would re-queue {plan}"
        if not task.path:
            raise ValueError("missing working directory")
        # pueue accepts integer seconds. Round up so a fractional second cannot
        # release early. An immediate copy enters the usual stashed admission path.
        delay = max(0, math.ceil((until - self._clock()).total_seconds()))
        new_id = self.client.add_stashed(task.command or task.original_command, group, label,
                                         working_directory=task.path, delay_seconds=delay or None)
        actions.append(f"add {new_id} in {group} for task {task.id}")
        self._submitted_lanes.add(self.settings.groups[group])
        return f"re-queued {plan} (new task {new_id})"

    def _reroute_copy(self, task: ExternalTask, lane_name: str, mode: str,
                      groups: Mapping[str, GroupState], actions: list[str]) -> str:
        """One stashed copy of a declined task for ``lane_name`` (D50): the same command,
        working directory and task folder, in a running governed group of that lane, labelled
        ``-rr`` (``-rr2`` ...). Stashed with no delay, it is admitted like any task (guards,
        the owner's words, the order file). The finished original and running work are untouched."""
        group = next((name for name, mapped in self.settings.groups.items()
                      if mapped == lane_name and name in groups and groups[name].status == RUNNING), None)
        if group is None:
            return f"not copied: no running governed group runs lane {lane_name}"
        label = routing.reroute_label(task.label or str(task.id))
        plan = f"task {task.id} as {label} in group {group} (lane {lane_name}), stashed for admission"
        if mode == SHADOW:
            return f"would reroute {plan}"
        new_id = self.client.add_stashed(task.command or task.original_command, group, label,
                                         working_directory=task.path, delay_seconds=None)
        actions.append(f"add {new_id} in {group} for task {task.id}")
        self._submitted_lanes.add(lane_name)
        return f"rerouted {plan} (new task {new_id})"

    # -- research before a run (D51) ---------------------------------------------------------

    def _load_research(self) -> dict[str, dict[str, Any]]:
        if self._research_state is None:
            data = _read_json(self.research_path)
            raw = data.get("research") if isinstance(data, Mapping) else None
            self._research_state = ({str(k): dict(v) for k, v in raw.items() if isinstance(v, Mapping)}
                                    if isinstance(raw, Mapping) else {})
        return self._research_state

    def _research(self, candidates: Sequence[ExternalTask], profiles: Mapping[int, TaskProfile],
                  by_id: Mapping[int, ExternalTask], groups: Mapping[str, GroupState], mode: str, now: datetime,
                  actions: list[str], errors: list[str], notes: list[str]) -> dict[int, tuple[str, str]]:
        """``task id -> (hold | note, why)`` for the research step of ``[governor.research]``.

        Each new task in a governed group waits until a research task has run for its brief:
        the governor adds one, stashed, in a group of the research lane (run mode), and once
        it has written ``RESEARCH.md`` puts that report into the brief (``attach``) and holds
        the task for one more tick, so every admission check reads the brief as it now
        stands. A changed brief is researched again; the research block itself does not count
        as a change. Paused tasks and research tasks themselves (``-rs``) are left out.
        Nothing running is touched: a research task is a new queue entry."""
        settings = self.settings.research
        if not settings.enabled:
            return {}
        state = self._load_research()
        out: dict[int, tuple[str, str]] = {}
        changed = False
        kind = "hold" if settings.mode == "hold" else "note"
        for task in candidates:
            if task.status == PAUSED or research.is_research_label(task.label):
                continue
            profile = profiles.get(task.id)
            if profile is None or profile.lane is None:
                continue
            if profile.folder is None or not profile.brief_file:
                out[task.id] = ("note", "research skipped: the task has no folder with a brief to research for")
                continue
            brief_path = profile.folder / profile.brief_file
            try:
                text = brief_path.read_text(encoding="utf-8")
            except OSError as exc:
                out[task.id] = (kind, f"research: cannot read {profile.brief_file}: {exc}")
                continue
            key = str(profile.folder)
            fp = research.brief_fingerprint(text)
            record = state.get(key)
            same = record is not None and record.get("fp") == fp
            if same and record.get("status") == "done":
                continue
            if same and record.get("status") in ("pending", "failed"):
                found, why = self._research_outcome(record, by_id, profile.folder)
                if found == "running":
                    out[task.id] = (kind, f"waiting for research task {record.get('task')} ({settings.lane}) to look "
                                          f"for reusable work and missed points before this task runs")
                    continue
                if found == "done":
                    if mode != RUN:
                        out[task.id] = (kind, f"research task {record.get('task')} wrote {research.REPORT_FILE}; "
                                              f"shadow mode: it is not put into the brief")
                        continue
                    note = self._attach_research(brief_path, text, profile.folder, errors)
                    record.update(status="done", done=to_iso(now))
                    changed = True
                    out[task.id] = (kind, f"research from {settings.lane} {note}; the task is released at the next "
                                          f"tick, once every check has read the brief as it now stands")
                    continue
                if record.get("status") != "failed" or record.get("why") != why:
                    record.update(status="failed", why=why)
                    changed = True
            attempts = int(record.get("attempts", 0)) if same else 0
            if same and record.get("status") == "failed" and attempts >= settings.attempts:
                why = f"research failed {attempts} time{'s' if attempts != 1 else ''} ({record.get('why')})"
                if settings.on_failure == "hold":
                    out[task.id] = (kind, f"{why}; write {research.REPORT_FILE} in the task folder by hand to go on, "
                                          f"or set [governor.research] on_failure = \"release\"")
                else:
                    out[task.id] = ("note", f"{why}; released without it ([governor.research] on_failure = \"release\")")
                continue
            action, why, new_id, label = self._submit_research(task, profile.folder, brief_path, text, groups, mode,
                                                                actions, errors)
            if new_id is not None:
                state[key] = {"fp": fp, "task": new_id, "label": label, "status": "pending", "attempts": attempts + 1,
                              "at": to_iso(now)}
                changed = True
            out[task.id] = (kind if action == "hold" else "note", why)
        if changed and mode == RUN and self.record:
            if not self._save_json(self.research_path, {"research": state}):
                errors.append(f"cannot save {research.STATE_FILE}; a research task may be added again")
        return out

    def _research_outcome(self, record: Mapping[str, Any], by_id: Mapping[int, ExternalTask],
                          folder: Path) -> tuple[str, str]:
        """``("running" | "done" | "failed", why)`` for a research record: done once a
        ``RESEARCH.md`` newer than the request is in the folder, whoever wrote it."""
        since = from_iso(str(record.get("at") or ""))
        report_path = folder / research.REPORT_FILE
        try:
            fresh = report_path.is_file() and (since is None or report_path.stat().st_mtime >= since.timestamp() - 1)
        except OSError:
            fresh = False
        task = by_id.get(int(record.get("task") or -1)) if str(record.get("task") or "").isdigit() else None
        label = str(record.get("label") or "")
        copies = [item for item in by_id.values() if label and item.label and item.label.startswith(label)
                  and research.is_research_label(item.label) and item.status != DONE]
        if (task is not None and task.status != DONE) or copies:
            return "running", ""
        if fresh:
            return "done", ""
        if task is None:
            return "failed", f"task {record.get('task')} left the queue without writing {research.REPORT_FILE}"
        if task.succeeded:
            return "failed", f"task {task.id} ended without writing {research.REPORT_FILE}"
        return "failed", f"task {task.id} ended {task.result or 'unsuccessfully'}"

    def _attach_research(self, brief_path: Path, text: str, folder: Path, errors: list[str]) -> str:
        settings = self.settings.research
        if not settings.attach:
            return f"is in {research.REPORT_FILE} ([governor.research] attach = false)"
        try:
            found = (folder / research.REPORT_FILE).read_text(encoding="utf-8")
            brief_path.write_text(research.attach(text, settings.lane, found, settings.max_chars), encoding="utf-8")
        except OSError as exc:
            errors.append(f"cannot put {research.REPORT_FILE} into {brief_path.name}: {exc}")
            return f"is in {research.REPORT_FILE} (it could not be put into the brief: {exc})"
        return f"was put into {brief_path.name}, after the owner's words and the analysis"

    def _submit_research(self, task: ExternalTask, folder: Path, brief_path: Path, text: str,
                         groups: Mapping[str, GroupState], mode: str, actions: list[str],
                         errors: list[str]) -> tuple[str, str, int | None, str]:
        """``(hold | note, why, new task id, label)``; the id is ``None`` when nothing was added."""
        settings = self.settings.research
        names = [settings.group] if settings.group else [name for name, lane in self.settings.groups.items()
                                                          if lane == settings.lane]
        group = next((name for name in names if name in groups and groups[name].status == RUNNING), None)
        if group is None:
            return "hold", f"research: no running queue group of lane {settings.lane} to add the research task to", None, ""
        label = research.research_label(task.label or str(task.id))
        request_path = folder / research.REQUEST_FILE
        report_path = folder / research.REPORT_FILE
        command = research.fill_command(settings.command, {
            "task_dir": str(folder), "brief": str(brief_path), "request": str(request_path),
            "report": str(report_path), "log_dirs": list(settings.log_dirs)})
        plan = f"{label} in group {group} (lane {settings.lane})"
        if mode != RUN:
            return "hold", f"waiting for research: would add {plan} to read the owner's log folders first", None, label
        try:
            request_path.write_text(research.request_text(ownerwords.quoted_request(text), brief_path,
                                                          settings.log_dirs, report_path, settings.lane),
                                    encoding="utf-8")
            new_id = self.client.add_stashed(command, group, label, working_directory=task.path or str(folder),
                                             delay_seconds=None)
        except Exception as exc:  # noqa: BLE001 - the task waits; the owner reads why
            errors.append(f"cannot add the research task for task {task.id}: {exc}")
            return "hold", f"research: the research task could not be added ({exc})", None, label
        actions.append(f"add {new_id} in {group} to research for task {task.id}")
        self._submitted_lanes.add(settings.lane)
        return "hold", (f"waiting for research: added task {new_id} ({plan}), which reads the owner's log folders for "
                        f"reusable work and missed points before this task runs"), new_id, label

    def _load_off_request(self) -> dict[str, dict[str, str]]:
        if self._off_request is None:
            data = _read_json(self.off_request_path)
            raw = data.get("off_request") if isinstance(data, Mapping) else None
            self._off_request = ({str(k): {key: str(value) for key, value in v.items()} for k, v in raw.items()
                                  if isinstance(v, Mapping)} if isinstance(raw, Mapping) else {})
        return self._off_request

    def _mark_off_request(self, task: ExternalTask, why: str, mode: str, now: datetime) -> None:
        marks = self._load_off_request()
        marks[str(task.id)] = {"end": to_iso(task.end) if task.end else "", "why": why, "at": to_iso(now)}
        if mode == RUN and self.record:
            self._save_json(self.off_request_path, {"off_request": marks})

    def _recheck_off_request(self, tasks: Sequence[ExternalTask], mode: str) -> list[str]:
        """Drop a mark when its task id now belongs to other work, or when a reviewer's
        ``REQUEST_CHECK.md`` written after the mark says ``Request check: met``."""
        marks = self._load_off_request()
        if not marks:
            return []
        notes: list[str] = []
        by_id = {str(task.id): task for task in tasks}
        changed = False
        for key, mark in list(marks.items()):
            task = by_id.get(key)
            if task is None:
                continue  # cleaned from the queue: the mark still holds an `after` on it
            if task.status != DONE or (to_iso(task.end) if task.end else "") != mark.get("end", ""):
                del marks[key]
                changed = True
                continue
            folder = self._safe_profile(task).folder
            path = folder / ownerwords.REQUEST_CHECK_FILE if folder is not None else None
            try:
                fresh = path is not None and path.is_file() and path.stat().st_mtime > from_iso(mark["at"]).timestamp()
            except (OSError, ValueError, KeyError):
                fresh = False
            if fresh and ownerwords.screen("Owner's request, verbatim: x", None, "",
                                           _read_text(path, []) or "").verdict == "met":
                del marks[key]
                changed = True
                notes.append(f"task {key}: {ownerwords.REQUEST_CHECK_FILE} now says the result meets the owner's request; "
                             f"tasks that wait for it may go")
        if changed and mode == RUN and self.record:
            self._save_json(self.off_request_path, {"off_request": marks})
        return notes

    def off_request_reason(self, task_id: int) -> str | None:
        """Why a finished task's result does not meet the owner's request, or None."""
        mark = self._load_off_request().get(str(task_id))
        if mark is None:
            return None
        return (f"its result does not meet the owner's request ({mark.get('why', '')}); it counts as done only once "
                f"a reviewer's {ownerwords.REQUEST_CHECK_FILE} says \"Request check: met\"")

    def _seen_path(self, mode: str) -> Path:
        return self.seen_path if mode == RUN else self.shadow_seen_path

    def _load_seen(self, mode: str) -> dict[str, str]:
        if mode not in self._seen:
            data = _read_json(self._seen_path(mode))
            seen = data.get("seen") if isinstance(data, Mapping) else None
            self._seen[mode] = {str(key): str(value) for key, value in seen.items()} if isinstance(seen, Mapping) else {}
        return self._seen[mode]

    def _save_json(self, path: Path, data: Mapping[str, Any]) -> bool:
        try:
            _ensure_state_dir(path.parent)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(dict(data), indent=1, sort_keys=True) + "\n", encoding="utf-8")
            temp.replace(path)
            return True
        except OSError:
            return False

    def _restore_holds(self, mode: str, now: datetime, errors: list[str]) -> None:
        """Once per governor: lane holds that finished tasks set and that still run, read from
        the ``outcome`` rows of the decision log (either mode). A governor started after the
        failure was seen, by another process or in the other mode, holds the lane all the same."""
        if self._holds_restored:
            return
        self._holds_restored = True
        for row in _tail_records(self.log_path, HOLDS_READ_LIMIT):
            if row.get("event") != "outcome" or not row.get("lane") or not row.get("hold_lane_until"):
                continue
            try:
                until = from_iso(str(row["hold_lane_until"]))
            except ValueError:
                continue
            lane = str(row["lane"])
            if until <= now or (lane in self._lane_holds and self._lane_holds[lane][0] >= until):
                continue
            why = (f"lane {lane} is held until {until:%Y-%m-%d %H:%M} UTC: task {row.get('task')} ended with "
                   f"{row.get('class') or row.get('decision')} ({row.get('evidence') or 'see the decision log'})")
            self._lane_holds[lane] = (until, why)
            if mode == RUN and self.record and self.hold_lane is not None:
                try:
                    self.hold_lane(lane, until)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"cannot record the hold of lane {lane}: {exc}")

    # -- paused tasks ------------------------------------------------------------------

    def _load_resumed(self) -> dict[str, str]:
        if self._resumed is None:
            if _unreadable(self.resumed_path, "resumed"):
                # fail closed: without the record a task the owner paused again would be resumed a second time
                self._resumed = {str(task_id): "" for task_id in self._resumable}
                self._state_errors.append(f"cannot read {self.resumed_path.name}; every paused_by_governor task counts as "
                                          f"resumed already, so none is resumed until the file is fixed or removed")
                return self._resumed
            data = _read_json(self.resumed_path)
            resumed = data.get("resumed") if isinstance(data, Mapping) else None
            self._resumed = {str(k): str(v) for k, v in resumed.items()} if isinstance(resumed, Mapping) else {}
        return self._resumed

    def _may_resume(self, task: ExternalTask) -> bool:
        """A paused task listed in ``paused_by_governor`` is resumed once. A later pause of the
        same task came from the owner (the governor never pauses anything), so it stays paused,
        also after a restart: resumed ids are kept in the state directory."""
        return task.id in self._resumable and str(task.id) not in self._load_resumed()

    def left_alone_reason(self, task: ExternalTask) -> str:
        """Why a paused task of a governed group is neither resumed nor counted."""
        if task.id in self._resumable:
            return ("paused again after the governor resumed it once; a later pause is the owner's, so it is left alone "
                    "and not counted")
        return ("paused outside the governor; only tasks in [governor] paused_by_governor are resumed, so it is left "
                "alone and not counted")

    def _left_alone_note(self, tasks: Sequence[ExternalTask]) -> list[str]:
        """One tick note naming the paused tasks the governor leaves alone (they hold no group or
        lane slot), written when that set changes, not on every tick."""
        ids = tuple(sorted(task.id for task in tasks))
        if ids == self._left_alone_noted:
            return []
        self._left_alone_noted = ids
        if not ids:
            return []
        owners = [str(task.id) for task in sorted(tasks, key=lambda item: item.id) if task.id not in self._resumable]
        again = [str(task.id) for task in sorted(tasks, key=lambda item: item.id) if task.id in self._resumable]
        parts = ([f"{', '.join(owners)} (paused outside the governor; not in [governor] paused_by_governor)"] if owners else [])
        parts += [f"{', '.join(again)} (paused again after the governor resumed it once)"] if again else []
        return [f"paused tasks left alone and not counted against any group or lane limit: {'; '.join(parts)}"]

    def _mark_resumed(self, task: ExternalTask) -> None:
        resumed = self._load_resumed()
        resumed[str(task.id)] = to_iso(task.start) if task.start else ""
        if self.record:
            self._save_json(self.resumed_path, {"resumed": dict(resumed)})

    # -- inputs ------------------------------------------------------------------------

    def _safe_profile(self, task: ExternalTask) -> TaskProfile:
        """``_profile``, or a profile that holds the task when its folder cannot be read at all:
        one bad task folder must not stop the tick for every other task."""
        try:
            return self._profile(task)
        except Exception as exc:  # noqa: BLE001 - files written by anyone, in any shape
            why = f"its task folder could not be read: {type(exc).__name__}: {exc}"
            return TaskProfile(
                lane=self.settings.groups.get(task.group), seat=None, resources=(), effort=None, effort_reason="",
                estimate_minutes=estimate_minutes(Quota(), None), tags=(), folder=None, notes=(why,), problem=why,
            )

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
            errors.append(f"{_HARDWARE_ERROR}: {exc}")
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

    # -- lane caps that follow free memory ([lanes.X.scale]) ------------------------

    def _scaled(self, lane_name: str) -> bool:
        lane = self.config.lane(lane_name)
        return lane is not None and lane.scale is not None

    def _scale_lanes(self) -> dict[str, Any]:
        lanes = {}
        for lane_name in dict.fromkeys(self.settings.groups.values()):
            lane = self.config.lane(lane_name)
            if lane is not None and lane.scale is not None:
                lanes[lane_name] = lane.scale
        return lanes

    def _scale(self, mode: str, reading: HardwareReading | None,
               now: datetime) -> tuple[list[ScaleChange], dict[str, int]]:
        """Each scaled lane's cap for this tick, from the readings averaged over the last
        ``[hardware] cpu_samples`` ticks (a single noisy sample does not move it). A lower cap
        applies at once; a higher one only once the average has asked for it on every tick for
        the lane's ``raise_after_s`` (lower fast, raise slow)."""
        lanes = self._scale_lanes()
        if not lanes:
            return [], {}
        if self._scale_caps is None:
            self._load_scale_state()
        assert self._scale_caps is not None
        mode = self.scale_mode or mode  # gov explain decides as shadow with the caps gov run has in force
        current = self._scale_caps.setdefault(mode, {})
        raising = self._raise_since.setdefault(mode, {})
        if reading is not None:
            free_vram = [gpu.vram_total_mb - gpu.vram_used_mb for gpu in reading.gpus if gpu.vram_total_mb > 0]
            self._memory.append({"at": now, "ram_free_mb": reading.ram_free_mb,
                                 "vram_free_mb": min(free_vram) if free_vram else None})
        averaged: dict[str, float | None] = {}
        for measure in ("ram_free_mb", "vram_free_mb"):
            values = [sample[measure] for sample in self._memory if sample[measure] is not None]
            averaged[measure] = sum(values) / len(values) if values else None
        samples = len(self._memory)
        span = (now - self._memory[0]["at"]).total_seconds() if self._memory else 0.0
        changes: list[ScaleChange] = []
        for lane_name, lane_scale in lanes.items():
            previous = current.get(lane_name)
            allowed = {min(band.cap, lane_scale.max_parallel) for band in lane_scale.bands}
            if previous is not None and previous not in allowed:
                previous = None  # no band sets this cap (bands or max_parallel changed, or a bad file): decide afresh
            if reading is None:  # no reading: keep the cap (nothing is released without a reading anyway)
                raising.pop(lane_name, None)  # and a raise must be asked for again on readings
                if previous is None:
                    current[lane_name] = lane_scale.start_cap
                continue
            decision = lane_scale.decide(previous, averaged)
            waited: float | None = None
            if previous is not None and decision.cap > previous:
                since = raising.setdefault(lane_name, now)
                waited = (now - since).total_seconds()
                if waited < lane_scale.raise_after_s:
                    continue  # raise slow: the higher band has not held long enough yet
            raising.pop(lane_name, None)
            if decision.cap != previous:
                why = decision.why(averaged) if decision.band is not None else (
                    "no band matches yet; it starts at the lowest band cap")
                if waited is not None:
                    why += f" and has been for {waited:.0f} s (raise_after_s {lane_scale.raise_after_s:g})"
                shown = {measure: averaged[measure] for measure in sorted(lane_scale.measures)}
                changes.append(ScaleChange(lane_name, previous, decision.cap, lane_scale.max_parallel, why, shown,
                                           samples, span, None if waited is None else lane_scale.raise_after_s))
                current[lane_name] = decision.cap
        if changes and self.record:
            self._save_scale_state()
        return changes, dict(current)

    def _load_scale_state(self) -> None:
        """Read ``governor_scale.json`` once: the caps per mode, and for run mode the group
        parallels the scaling set and the owner's parallel from before it first lowered them
        (``run_groups``), so a restart while a cap is lowered raises the group again later."""
        data = _read_json(self.scale_path)
        self._scale_caps = {}
        if not isinstance(data, Mapping):
            return
        for saved_mode, caps in data.items():
            if saved_mode == SCALE_GROUPS_KEY:
                continue
            if isinstance(caps, Mapping):
                self._scale_caps[str(saved_mode)] = {str(lane): int(cap) for lane, cap in caps.items()
                                                     if isinstance(cap, int) and not isinstance(cap, bool)}
        saved = data.get(SCALE_GROUPS_KEY)
        if not isinstance(saved, Mapping):
            return
        for group, entry in saved.items():
            if not isinstance(entry, Mapping):
                continue
            owner, set_to = entry.get("owner"), entry.get("set")
            if _is_int(owner) and owner >= 0:
                self._scale_owner.setdefault(str(group), owner)
            if _is_int(set_to) and set_to >= 1:
                self._scale_set.setdefault(str(group), set_to)

    def _save_scale_state(self) -> None:
        data: dict[str, Any] = {mode: dict(caps) for mode, caps in (self._scale_caps or {}).items()}
        groups = {group: {"owner": owner, **({"set": self._scale_set[group]} if group in self._scale_set else {})}
                  for group, owner in sorted(self._scale_owner.items())}
        if groups:
            data[SCALE_GROUPS_KEY] = groups
        self._save_json(self.scale_path, data)

    def _apply_scale(self, caps: Mapping[str, int], groups: dict[str, GroupState], actions: list[str],
                     errors: list[str], notes: list[str]) -> None:
        """Run mode: a scaled lane's group parallel follows its cap. Lowering only stops new
        releases; running tasks go on (the governor never pauses or stops anything, D35). The
        parallel is raised again only where the scaling lowered it, never above the group's
        own earlier value, unless ``[governor] raise_parallel = true``. What the scaling set
        and the owner's earlier value are kept in ``governor_scale.json`` (``run_groups``): a
        restart while the cap is lowered still raises the group once memory is back. Only a
        parallel changed outside the governor gives the group back to its owner."""
        before = (dict(self._scale_set), dict(self._scale_owner))
        for group, lane in self.settings.groups.items():
            cap, state = caps.get(lane), groups.get(group)
            if cap is None or state is None:
                continue
            parallel = state.parallel
            set_before = self._scale_set.get(group)
            if set_before is not None and parallel != set_before:
                notes.append(f"group {group} parallel was changed to {parallel or 'unlimited'} outside the governor; "
                             f"the scaled cap for lane {lane} no longer raises it")
                self._scale_set.pop(group, None)
                self._scale_owner[group] = parallel or 0
                set_before = None
            target = None
            if not parallel or parallel > cap:  # 0 = unlimited; None = the queue did not say
                target = cap
                if set_before is None and group not in self._scale_owner:
                    self._scale_owner[group] = parallel or 0
            elif parallel < cap:
                owner = self._scale_owner.get(group, parallel)
                ceiling = cap if owner == 0 or self.settings.raise_parallel else min(cap, owner)
                if ceiling > parallel and (set_before is not None or self.settings.raise_parallel):
                    target = ceiling
            if target is None or target == parallel:
                continue
            try:
                self.client.set_parallel(group, target)
            except Exception as exc:
                errors.append(f"parallel {group} {target} failed: {exc}")
                continue
            actions.append(f"parallel {group} {target}")
            groups[group] = GroupState(state.status, target)
            self._scale_set[group] = target
        if self.record and (dict(self._scale_set), dict(self._scale_owner)) != before:
            self._save_scale_state()

    def _lane_cap(self, lane_name: str) -> int | None:
        lane = self.config.lane(lane_name)
        return lane.max_parallel if lane is not None else None

    def _apply_parallel(self, groups: dict[str, GroupState], actions: list[str], errors: list[str], notes: list[str]) -> None:
        """Run mode, first tick: a governed group whose parallel is above its lane cap (or
        unlimited) is lowered to the cap. A lower limit is the owner's and is never raised
        (REQUIREMENTS v1.1 item 2), unless ``[governor] raise_parallel = true``."""
        ok = True
        for group, lane in self.settings.groups.items():
            if self._scaled(lane):
                continue  # its parallel follows the scaled cap (_apply_scale)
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
            if state.parallel and state.parallel < cap and not self.settings.raise_parallel:
                notes.append(f"group {group} parallel {state.parallel} is below lane {lane} cap {cap}; left alone "
                             f"(an owner's lower limit is never raised; [governor] raise_parallel = true allows it)")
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
            if cap is None or state is None or state.parallel == cap:
                continue
            if self._scaled(lane):
                # the scaling moves this group's parallel at or below max_parallel; only one above it
                # (or unlimited) is drift, and shadow mode would never say so otherwise
                if state.parallel and state.parallel < cap:
                    continue
                drift.append(f"group {group} parallel is {state.parallel or 'unlimited'}, lane {lane} cap is {cap} "
                             f"(its [lanes.{lane}.scale] cap is never above that)")
                continue
            if state.parallel and state.parallel < cap and not self.settings.raise_parallel:
                continue  # an owner's lower limit; said once when run mode starts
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

    def _config_rows(self, mode: str, at: str) -> list[dict[str, Any]]:
        """One ``config_notes`` row when what this config load has said differs from the newest
        such row in the log: once per load, not per tick, and none at all when a restart
        finds the same notes. An empty list is written when the last load had notes and
        this one has none, so a reader of the newest row is never told something stale."""
        if not self.record:
            return []
        said = self.config_said.said(mode)
        if mode not in self._config_logged:
            self._config_logged[mode] = confignotes.newest(_tail_records(self.log_path, HOLDS_READ_LIMIT), mode,
                                                           CONFIG_NOTES_EVENT)
        if said == self._config_logged[mode]:
            return []
        self._config_logged[mode] = said
        return [{"at": at, "mode": mode, "event": CONFIG_NOTES_EVENT, "notes": list(said)}]

    def _log_tick(self, result: TickResult, taken: Mapping[int, bool], by_id: Mapping[int, ExternalTask] | None = None) -> None:
        at = to_iso(result.at)
        records: list[dict[str, Any]] = []
        if result.reading is not None or any(_HARDWARE_ERROR in error for error in result.errors):
            reading = reading_record(result.reading, result.errors)
            if reading_changed(self._last_reading.get(result.mode), reading):
                self._last_reading[result.mode] = reading
                records.append({"at": at, "mode": result.mode, "event": "reading", **reading})
        for action in result.actions_taken:
            if action.startswith("parallel "):
                group, value = action[len("parallel "):].rsplit(" ", 1)
                records.append({"at": at, "mode": result.mode, "event": "parallel", "group": group, "value": int(value)})
        for change in result.scale_changes:
            records.append({"at": at, "mode": result.mode, "event": "scale", **change.to_dict()})
        records.extend(self._config_rows(result.mode, at))
        for error in result.errors:
            records.append({"at": at, "mode": result.mode, "event": "error", "detail": error})
        for event in result.idle:
            records.append({**event.to_dict(), "at": at, "mode": result.mode, "event": "idle"})
        for item in result.started_unreleased:
            records.append({"at": at, "mode": result.mode, "event": unreleased.EVENT, **item.to_dict()})
        for item in result.owed:
            records.append({"at": at, "mode": result.mode, "event": debt.EVENT, **item.to_dict()})
        if result.disk_sizes:
            records.append({"at": at, "mode": result.mode, "event": diskwatch.EVENT,
                            "tasks": [sample.to_dict() for sample in result.disk_sizes]})
        for grower in result.disk_warnings:
            records.append({"at": at, "mode": result.mode, "event": DISK_WARN_EVENT, **grower.to_dict()})
        for pause in result.pauses:
            records.append({"at": at, "mode": result.mode, "event": pause.event, **pause.to_dict()})
        records.extend(dict(row) for row in result.hazard_rows)
        for outcome in result.outcomes:
            task = (by_id or {}).get(outcome.task_id)
            record = {"at": at, "mode": result.mode, "event": "outcome", **outcome.to_dict(), "taken": True}
            if task is not None:
                record["group"] = task.group
                record["label"] = task.label
                record["result"] = task.describe()
            records.append(record)
        for decision in result.decisions:
            # by the reasons' templates: a live number (free VRAM, a count) that moves is no change (issue 49);
            # the row written keeps the numbers of the tick that logged it
            key = (result.mode, decision.action, reason_key(decision.reasons), decision.via)
            if decision.action != RELEASE and self._last_logged.get(decision.task_id) == key:
                continue  # unchanged since the last tick
            self._last_logged[decision.task_id] = key
            task = (by_id or {}).get(decision.task_id)
            record = {"at": at, "mode": result.mode, **decision.to_dict(), "taken": bool(taken.get(decision.task_id))}
            if task is not None:
                record["group"] = task.group
                record["label"] = task.label
            records.append(record)
        if not records:
            # one line per tick even when nothing changed, so a reader can tell "the governor ran and
            # nothing changed" from "the governor was not running" (`gov agreement` needs that)
            records.append({"at": at, "mode": result.mode, "event": "tick", "candidates": len(result.decisions)})
        if not self.record:
            return
        try:
            _ensure_state_dir(self.log_path.parent)
            with self.log_path.open("a", encoding="utf-8") as stream:
                for record in records:
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass  # the decisions are still returned; a full disk must not stop the governor


# Live values in a reason or a note: amounts with a unit (MB, GB, %, C, W, min, s, h) and counts
# ("2 of its 2", "(1/1 running)"). An unchanged hold is logged and printed once (issue 49): its key
# is the text with these masked, so a reading that moves by a few MB does not log it again, while
# a check that starts or stops holding does. Ids, GPU indexes, names and times are kept.
_LIVE_AMOUNT = re.compile(r"-?\d+(?:[.,]\d+)*\s?(?:MB|GB|KB|%|C\b|W\b|weighted min\b|min\b|s\b|h\b)")
_LIVE_COUNT = re.compile(r"\b\d+ of (its )?\d+\b|\(\d+/\d+ running\)|\b\d+ warming task")


def reason_template(text: str) -> str:
    """``text`` with its live values masked: the key an unchanged hold is logged once by."""
    masked = _LIVE_COUNT.sub(lambda match: "# of " + (match.group(1) or "") + "#" if " of " in match.group(0)
                             else "(#/# running)" if match.group(0).startswith("(") else "# warming task", text)
    return _LIVE_AMOUNT.sub(lambda match: "#" + re.sub(r"^-?[\d.,]+\s?", "", match.group(0)), masked)


def reason_key(texts: Iterable[str]) -> tuple[str, ...]:
    return tuple(reason_template(str(text)) for text in texts)


_HARDWARE_ERROR = "cannot read the hardware"
READING_STEP_RAM_MB = 256  # a reading row is written again only after a change of at least this much free RAM,
READING_STEP_CPU = 5.0  # this many CPU percentage points (instant or average),
READING_STEP_VRAM_MB = 256  # or this much used VRAM on any GPU; any change in GPUs or probe errors always counts


def reading_record(reading: HardwareReading | None, errors: Sequence[str] = ()) -> dict[str, Any]:
    """The hardware reading a tick decided on, as a compact decision-log row (``event: reading``)."""
    probe = [error for error in errors if _HARDWARE_ERROR in error]
    if reading is None:
        return {"missing": True, "probe_errors": probe or ["no hardware reading"]}
    row: dict[str, Any] = {
        "ram_free_mb": round(reading.ram_free_mb),
        "ram_total_mb": round(reading.ram_total_mb),
        "cpu_percent": round(reading.cpu_percent, 1),
        "cpu_avg_percent": None if reading.cpu_avg_percent is None else round(reading.cpu_avg_percent, 1),
        "gpus": [{"index": gpu.index, "vram_used_mb": round(gpu.vram_used_mb), "vram_total_mb": round(gpu.vram_total_mb)}
                 for gpu in reading.gpus],
    }
    if reading.gpu_note or probe:
        row["probe_errors"] = [*probe, *([reading.gpu_note] if reading.gpu_note else [])]
    return row


def reading_changed(old: Mapping[str, Any] | None, new: Mapping[str, Any]) -> bool:
    """Whether ``new`` differs from the last written reading row by more than a small step."""
    if old is None or old.get("missing") or new.get("missing"):
        return old != new
    if old.get("probe_errors") != new.get("probe_errors") or old.get("ram_total_mb") != new.get("ram_total_mb"):
        return True
    if abs(new["ram_free_mb"] - old["ram_free_mb"]) >= READING_STEP_RAM_MB:
        return True
    for key in ("cpu_percent", "cpu_avg_percent"):
        before, after = old.get(key), new.get(key)
        if (before is None) != (after is None) or (after is not None and abs(after - before) >= READING_STEP_CPU):
            return True
    old_gpus = {gpu["index"]: gpu for gpu in old.get("gpus", ())}
    new_gpus = {gpu["index"]: gpu for gpu in new.get("gpus", ())}
    if old_gpus.keys() != new_gpus.keys():
        return True
    return any(new_gpus[index]["vram_total_mb"] != old_gpus[index]["vram_total_mb"]
               or abs(new_gpus[index]["vram_used_mb"] - old_gpus[index]["vram_used_mb"]) >= READING_STEP_VRAM_MB
               for index in new_gpus)


@dataclass
class _Ordering:
    """The order file's positions and the resolved ``after`` lists of one tick."""

    resolved: dict[int, list[tuple[str, int | None, str]]] = field(default_factory=dict)  # task -> (entry, id, problem)
    cycles: dict[int, tuple[int, ...]] = field(default_factory=dict)
    positions: dict[int, int] = field(default_factory=dict)  # task id -> 1-based place in the order file
    size: int = 0
    source: str = ""
    unlisted: str = ""  # the order file's rule for candidates it does not list; empty: no order file in use
    blocked: str = ""  # the order file exists but cannot be used: the hold reason of every new release
    why: dict[int, str] = field(default_factory=dict)  # task id -> the order file's one-line reason for it (D75)
    file_after: dict[int, tuple[str, ...]] = field(default_factory=dict)  # task id -> the order file's after entries
    held: dict[int, str] = field(default_factory=dict)  # task id -> its hold reason: the owner holds it in the file


class _TickState:
    """What one tick has counted so far: running and starting tasks, including the ones
    it released itself, so later candidates in the same tick see them. Everything is keyed
    by task id, so a task is never counted twice.

    A paused task holds no group or lane slot and no named resource slot: it does not run.
    A paused task the governor may resume is resumed before anything new starts in its lane
    (``waiting_resume``), so the running count never passes a cap once it runs again. That holds
    only while a free slot is all it waits for: one held by a lock, a named slot or the hardware
    could not use a freed lane slot, so it stops holding new work back until that clears."""

    def __init__(self, governor: Governor, now: datetime, by_id: Mapping[int, ExternalTask],
                 profiles: Mapping[int, TaskProfile], groups: Mapping[str, GroupState]):
        self.governor = governor
        self.now = now
        self.by_id = by_id
        self.profiles = profiles
        self.groups = groups
        self.released_lanes: dict[str, int] = {}
        self.order = _Ordering()
        self.scale_caps: Mapping[str, int] = {}  # lane -> cap its [lanes.X.scale] bands set this tick
        self.started_ids: list[int] = []  # released in this pass (both modes)
        self.waiting_resume: dict[str, list[int]] = {}  # lane -> paused tasks to resume before any new release
        self.research: dict[int, tuple[str, str]] = {}  # task id -> ("hold" | "note", why), the research step (D51)
        self._occupying: dict[int, Demands] = {}  # slots and locks in use, with the memory still to come
        self._warming: dict[int, Demands] = {}
        self._views: dict[int, JobView] = {}  # governed running and starting tasks, for the lane caps
        self._groups: dict[int, str] = {}  # running and starting tasks, for the group limits
        self.gpu_notes: list[str] = []  # gpu-heavy claims not counted this tick, and unsure checks
        self.growers: tuple[diskwatch.Growth, ...] = ()  # running task folders that grew, fastest first
        warmup = governor.warmup
        for task in by_id.values():
            if task.status == RUNNING:
                self._count(task, warming=task.start is not None and now - task.start < warmup)
            elif task.id in governor._released:
                self._count(task, warming=True)

    def resumed(self, task_id: int, lane: str) -> None:
        """A paused task was resumed in this pass: it no longer holds back new releases in its lane."""
        self.stop_waiting(task_id, lane)

    def stop_waiting(self, task_id: int, lane: str) -> None:
        """The paused task no longer holds back new releases in its lane in this pass."""
        waiting = self.waiting_resume.get(lane, [])
        if task_id in waiting:
            waiting.remove(task_id)

    def _count(self, task: ExternalTask, warming: bool) -> None:
        demands = self.demands(task)
        if task.status == PAUSED:
            demands = demands.without_amounts()  # a resumed task's memory is already in the reading
        if GPU_SLOT in demands.slots and not warming:
            unused, why = self.governor.gpu_slot_unused(task, self.profiles.get(task.id), self.now)
            if why:
                self.gpu_notes.append(why)
            if unused:  # the engine is closed: the task runs, but holds no unit of the GPU slot
                demands = replace(demands, slots=demands.slots - {GPU_SLOT})
        self._occupying[task.id] = demands
        if warming:
            self._warming[task.id] = demands
        self._groups[task.id] = task.group
        if self.governor.settings.groups.get(task.group):
            self._views[task.id] = self.view(task)

    def add_started(self, task: ExternalTask) -> None:
        self._count(task, warming=True)
        self.started_ids.append(task.id)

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

    def group_count(self, group: str, except_id: int | None = None) -> int:
        """Tasks holding a slot of ``group``, not counting ``except_id`` (a paused candidate holds its own)."""
        return sum(name == group for task_id, name in self._groups.items() if task_id != except_id)

    def views_except(self, task_id: int) -> list[JobView]:
        return [view for other, view in self._views.items() if other != task_id]

    def occupying_except(self, task_id: int) -> list[Demands]:
        return [demands for other, demands in self._occupying.items() if other != task_id]

    def lane_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for view in self._views.values():
            counts[view.lane] = counts.get(view.lane, 0) + 1
        return counts

    def demands(self, task: ExternalTask) -> Demands:
        task_profile = self.profiles.get(task.id)
        return counted_demands(self.governor.config, task_profile.demands if task_profile else Demands())[0]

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
            elif (off := self.governor.off_request_reason(dependency)) is not None:
                reasons.append(f"waits for task {dependency}: {off}")
        return reasons


# -- small helpers ---------------------------------------------------------------------


def counted_demands(config: Config, demands: Demands) -> tuple[Demands, tuple[str, ...]]:
    """What a task is counted as at admission, and a line for each amount that comes from
    ``[hardware.estimates.gpu-heavy]``: a GPU task that gives no RAM or no VRAM amount is
    counted with the estimate's."""
    if not demands.wants_gpu or (demands.ram_mb and demands.vram_mb):
        return demands, ()
    estimate = config.estimate("gpu-heavy")  # a GPU task that gave no amounts
    added = []
    if not demands.ram_mb and estimate.ram_mb:
        added.append(f"ram_mb:{estimate.ram_mb:g} from [hardware.estimates.gpu-heavy] ram_mb")
    if not demands.vram_mb and estimate.gpu_vram_mb:
        added.append(f"vram_mb:{estimate.gpu_vram_mb:g} from [hardware.estimates.gpu-heavy] gpu_vram_mb")
    return replace(demands, ram_mb=demands.ram_mb or estimate.ram_mb, vram_mb=demands.vram_mb or estimate.gpu_vram_mb,
                   gpu=True), tuple(added)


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


def _takes_keyword(function: Callable[..., Any], name: str) -> bool:
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters or any(item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters.values())


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _unreadable(path: Path, key: str) -> bool:
    """The state file exists but is not a JSON object with a ``key`` object (a torn write, a hand edit)."""
    if not path.exists():
        return False
    data = _read_json(path)
    return not (isinstance(data, Mapping) and isinstance(data.get(key), Mapping))


def _tail_records(path: Path, limit: int) -> list[dict[str, Any]]:
    """The JSON object lines of the newest ``limit`` bytes of a log; unreadable lines are skipped."""
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            if size > limit:
                stream.seek(size - limit)
                stream.readline()  # a partial first line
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
