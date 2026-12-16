"""``trefoil init --governor``: a starter ``trefoil.toml`` for governing an existing pueue queue.

It looks at three things and writes what it found, with a comment saying why:

- the queue groups in ``pueue status --json``, each mapped to a lane the user confirms
  (or left ungoverned, the default when nobody confirmed a lane);
- one hardware reading, turned into absolute RAM, VRAM and CPU limits (D34);
- the agent CLIs found on PATH.

Everything here is pure: the CLI passes in what it read (a ``PueueClient``, a reading, the
adapters), so tests use fakes. Nothing is released, paused or changed in the queue; the
file ends by pointing at shadow mode, which only logs decisions.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from trefoil.config import BUILTIN_LANES
from trefoil.executors.pueue import PueueError

# The share of RAM kept free, and the bounds of that floor, in MB.
RAM_FREE_SHARE = 0.15
RAM_FREE_MIN_MB = 2048
RAM_FREE_MAX_MB = 8192
# The share of the smallest card that GPU work may fill, counting the new task's estimate.
VRAM_USED_SHARE = 0.85
CPU_AVG_MAX = 85
SKIP = "-"  # the answer (or --map value) that leaves a group ungoverned
_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class GroupFinding:
    """One pueue group as ``pueue status --json`` showed it."""

    name: str
    status: str = ""
    parallel: int | None = None  # pueue's parallel_tasks; 0 means no limit
    tasks: Mapping[str, int] = field(default_factory=dict)  # status -> count
    guess: str | None = None  # the lane this group probably feeds
    guess_why: str = ""
    seen: bool = True  # False for a group named only on the command line

    def describe(self) -> str:
        total = sum(self.tasks.values())
        parts = [f"{total} task{'' if total == 1 else 's'}"]
        if total:
            parts[0] += " (" + ", ".join(f"{count} {state.lower()}" for state, count in sorted(self.tasks.items())) + ")"
        if self.parallel is not None:
            parts.append("parallel " + ("unlimited" if self.parallel == 0 else str(self.parallel)))
        if self.status and self.status != "Running":
            parts.append(f"group {self.status.lower()}")
        if not self.seen:
            return "not in pueue status (named with --map)"
        return ", ".join(parts)


@dataclass(frozen=True)
class CliFinding:
    lane: str
    command: str
    path: str | None


@dataclass(frozen=True)
class Limit:
    """One suggested ``[hardware.thresholds]`` value and the one-line reason for it."""

    key: str
    value: int
    why: str


@dataclass(frozen=True)
class Findings:
    groups: tuple[GroupFinding, ...]
    queue_note: str  # why there are no groups, when there are none
    clis: tuple[CliFinding, ...]
    limits: tuple[Limit, ...]
    hardware_note: str  # what the reading was, or why there is none
    pueue_exe: str = "pueue"


# -- reading -------------------------------------------------------------------------------


def read_queue(client: Any) -> tuple[tuple[GroupFinding, ...], str]:
    """The groups of the queue, with task counts and a lane guess. A queue that cannot be read
    gives no groups and a note; ``init`` still writes a file the user can complete by hand."""
    try:
        tasks, groups = client.read()
    except PueueError as exc:
        return (), "pueue status could not be read: " + "; ".join(exc.problems)
    counts: dict[str, Counter[str]] = {name: Counter() for name in groups}
    commands: dict[str, list[str]] = {name: [] for name in groups}
    for task in tasks:
        counts.setdefault(task.group, Counter())[task.status] += 1
        commands.setdefault(task.group, []).append(task.original_command or task.command)
    found = []
    for name in sorted(counts):
        state = groups.get(name)
        guess, why = guess_lane(name, commands.get(name, []))
        found.append(GroupFinding(
            name=name,
            status=state.status if state else "",
            parallel=state.parallel if state else None,
            tasks=dict(counts[name]),
            guess=guess,
            guess_why=why,
        ))
    note = "" if found else "pueue status shows no groups"
    return tuple(found), note


def guess_lane(group: str, commands: Sequence[str], lanes: Sequence[str] = BUILTIN_LANES) -> tuple[str | None, str]:
    """The lane a group probably feeds, and why: its name, else the CLI most of its task
    commands call. Only a guess: ``init`` asks the user to confirm it."""
    lowered = group.lower()
    if lowered in lanes:
        return lowered, "the group has the lane's name"
    named = [lane for lane in lanes if re.search(rf"(?<![a-z]){lane}(?![a-z])", lowered)]
    if len(named) == 1:
        return named[0], f"the group name contains {named[0]!r}"
    calls = Counter()
    for command in commands:
        hit = {lane for lane in lanes if re.search(rf"(?<![\w.-]){lane}(?:\.exe|\.cmd)?(?![\w.-])", command, re.IGNORECASE)}
        if len(hit) == 1:
            calls[hit.pop()] += 1
    if calls and commands:
        lane, count = calls.most_common(1)[0]
        if count * 2 > len(commands):
            return lane, f"{count} of its {len(commands)} task commands call {lane}"
    return None, ""


def find_clis(adapters: Mapping[str, Any], lanes: Iterable[str] = BUILTIN_LANES) -> tuple[CliFinding, ...]:
    """Where each agent CLI is, from the adapters' own lookup (the same one ``doctor`` uses)."""
    found = []
    for lane in lanes:
        adapter = adapters.get(lane)
        command = (getattr(adapter, "command", ()) or (lane,))[0]
        found.append(CliFinding(lane=lane, command=command, path=adapter.find() if adapter is not None else None))
    return tuple(found)


def suggest_limits(reading: Any, note: str = "") -> tuple[tuple[Limit, ...], str]:
    """Absolute limits from one reading, each with its reason, and a line about the reading.
    A value that cannot be read is suggested as 0 (not checked), never guessed."""
    if reading is None:
        why = f"no hardware reading ({note or 'unknown reason'}); set it by hand"
        return (
            Limit("ram_free_mb_min", 0, why),
            Limit("gpu_vram_used_mb_max", 0, why),
            Limit("cpu_avg_percent_max", CPU_AVG_MAX, "averaged over several readings, so one spike does not hold "
                                                      "work; 85 % leaves room for the desktop"),
        ), f"hardware could not be read: {note or 'unknown reason'}"
    limits = [_ram_limit(reading), _vram_limit(reading),
              Limit("cpu_avg_percent_max", CPU_AVG_MAX, "averaged over several readings, so one spike does not hold "
                                                        "work; 85 % leaves room for the desktop")]
    gpus = [gpu for gpu in reading.gpus if gpu.vram_total_mb > 0]
    gpu_text = ", ".join(f"{gpu.name} {_gb(gpu.vram_total_mb)} GB" for gpu in gpus) or (reading.gpu_note or "no GPU")
    summary = f"RAM {_gb(reading.ram_total_mb)} GB ({_gb(reading.ram_free_mb)} GB free now); GPU: {gpu_text}"
    return tuple(limits), summary


def _ram_limit(reading: Any) -> Limit:
    total = float(reading.ram_total_mb)
    if total <= 0:
        return Limit("ram_free_mb_min", 0, "the reading has no RAM total; set it by hand")
    value = _round_down(total * RAM_FREE_SHARE, 512)
    value = int(min(max(value, RAM_FREE_MIN_MB), RAM_FREE_MAX_MB, _round_down(total / 2, 512) or RAM_FREE_MIN_MB))
    why = (f"keeps {_gb(value)} GB of the {_gb(total)} GB free for the desktop and the tasks already running "
           f"(15 % of RAM, between 2 and 8 GB)")
    if reading.ram_free_mb < value:
        why += f"; only {_gb(reading.ram_free_mb)} GB is free now, so nothing would start yet"
    return Limit("ram_free_mb_min", value, why)


def _vram_limit(reading: Any) -> Limit:
    gpus = [gpu for gpu in reading.gpus if gpu.vram_total_mb > 0]
    if not gpus:
        return Limit("gpu_vram_used_mb_max", 0, f"no GPU reading ({reading.gpu_note or 'no GPU found'}): VRAM is not checked")
    smallest = min(gpus, key=lambda gpu: gpu.vram_total_mb)
    value = int(_round_down(smallest.vram_total_mb * VRAM_USED_SHARE, 256))
    which = "the card" if len(gpus) == 1 else "the smallest card"
    why = (f"GPU work starts only while used VRAM, with the new task's estimate, stays under 85 % of {which} "
           f"({_gb(smallest.vram_total_mb)} GB)")
    busy = [gpu for gpu in gpus if gpu.vram_used_mb > value]
    if busy:
        why += f"; GPU {busy[0].index} already uses {_gb(busy[0].vram_used_mb)} GB, so GPU work would wait"
    return Limit("gpu_vram_used_mb_max", value, why)


def _round_down(value: float, step: int) -> int:
    return int(math.floor(value / step) * step)


def _gb(mb: float) -> str:
    return f"{mb / 1024:.1f}".rstrip("0").rstrip(".")


# -- choosing lanes ------------------------------------------------------------------------


def parse_maps(values: Sequence[str], lanes: Sequence[str] = BUILTIN_LANES) -> tuple[dict[str, str | None], list[str]]:
    """``--map GROUP=LANE`` (or ``GROUP=-``) values, and the problems with them."""
    mapping: dict[str, str | None] = {}
    problems = []
    for value in values:
        group, sep, lane = value.partition("=")
        group, lane = group.strip(), lane.strip().lower()
        if not sep or not group:
            problems.append(f"--map {value!r}: write GROUP=LANE, or GROUP=- to leave the group ungoverned")
        elif lane != SKIP and lane not in lanes:
            problems.append(f"--map {value!r}: the lane must be one of {', '.join(lanes)} (or - to leave the group ungoverned)")
        elif _CONTROL.search(group):
            problems.append(f"--map {value!r}: the group name has a control character")
        else:
            mapping[group] = None if lane == SKIP else lane
    return mapping, problems


def choose_lanes(
    groups: Sequence[GroupFinding],
    given: Mapping[str, str | None],
    ask: Callable[[str], str] | None,
    lanes: Sequence[str] = BUILTIN_LANES,
) -> dict[str, str | None]:
    """The lane for every group: a ``--map`` value first, else the user's answer when someone
    is at the terminal (``ask``). A group nobody decided is left out (ungoverned): a guess is
    never taken without an answer, and the file shows it as a commented line instead."""
    chosen: dict[str, str | None] = {}
    for group in groups:
        if group.name in given:
            chosen[group.name] = given[group.name]
        elif ask is not None:
            chosen[group.name] = _ask_lane(group, ask, lanes)
    for name, lane in given.items():
        chosen.setdefault(name, lane)
    return chosen


def _ask_lane(group: GroupFinding, ask: Callable[[str], str], lanes: Sequence[str]) -> str | None:
    default = group.guess or SKIP
    hint = f"Enter = {group.guess} ({group.guess_why})" if group.guess else "Enter = leave it ungoverned"
    prompt = (f"pueue group {_plain(group.name)!r}: {group.describe()}.\n"
              f"  Lane for it: {', '.join(lanes)}, or - to leave it ungoverned [{hint}]: ")
    for _ in range(3):
        answer = (ask(prompt) or "").strip().lower() or default
        if answer in (SKIP, "skip", "none", "no", "n"):
            return None
        if answer in lanes:
            return answer
        prompt = f"  {answer!r} is not a lane; type {', '.join(lanes)} or -: "
    return None


# -- writing -------------------------------------------------------------------------------


def render_config(findings: Findings, chosen: Mapping[str, str | None]) -> str:
    """The starter ``trefoil.toml``: commented, valid TOML, ungoverned groups as comments."""
    governed = {group: lane for group, lane in chosen.items() if lane}
    by_lane: dict[str, list[str]] = {}
    for group, lane in governed.items():
        by_lane.setdefault(lane, []).append(group)
    groups = {group.name: group for group in findings.groups}
    for name in chosen:
        groups.setdefault(name, GroupFinding(name=name, seen=False))
    clis = {cli.lane: cli for cli in findings.clis}
    out: list[str] = [
        "# Starter trefoil.toml for governor mode, written by `trefoil init --governor`.",
        "#",
        "# First step: `trefoil gov shadow --once`. Shadow mode decides and logs, and releases nothing.",
        "# Read its decisions (`trefoil gov status`) before `trefoil gov run`. Every value below can be",
        "# changed; docs/QUICKSTART-governor.md and docs/examples/governor.toml explain each one.",
        "",
        "# -- lanes: one per agent CLI; max_parallel is your hard cap --------------------------------",
    ]
    found = {}
    for lane in BUILTIN_LANES:
        cli = clis.get(lane)
        command = cli.command if cli else lane
        found[lane] = f"{command} found at {_plain(cli.path)}" if cli and cli.path else f"{command} not found on PATH"
    out += [f"# {lane}: {found[lane]}; no queue group feeds it yet" for lane in BUILTIN_LANES if lane not in by_lane]
    for lane in BUILTIN_LANES:
        if lane not in by_lane:
            continue
        parallels = [groups[name].parallel for name in by_lane[lane] if groups[name].parallel]
        cap = max(parallels) if parallels else 1
        why = ("the parallel setting of its queue group now" if len(parallels) == 1
               else "the largest parallel setting of its queue groups now" if parallels
               else "one at a time until you raise it")
        out += ["", f"[lanes.{lane}]", f"# {found[lane]}", f'adapter = "{lane}"', f"max_parallel = {cap}  # {why}"]
    out += ["", "# -- hardware: absolute limits (D34); 0 = not checked --------------------------------------",
            "", "[hardware.thresholds]", f"# read now: {_plain(findings.hardware_note)}"]
    values = {limit.key: limit for limit in findings.limits}
    absolute_for_percent = {"cpu_percent": "cpu_avg_percent_max", "ram_percent": "ram_free_mb_min",
                            "gpu_vram_percent": "gpu_vram_used_mb_max"}
    for percent, absolute in absolute_for_percent.items():
        if values.get(absolute) and values[absolute].value:
            out.append(f"{percent} = 0  # the absolute limit below replaces the percent one")
    for limit in findings.limits:
        out.append(f"{limit.key} = {limit.value}  # {_plain(limit.why)}")
    out += ["", "# -- the governor ---------------------------------------------------------------------------",
            "", "[governor]"]
    out.append(f"pueue_exe = {_string(findings.pueue_exe)}")
    out += ["# The owner's words (GOVERNOR.md 8.13, 8.14): set here, so these checks hold from the first day. Left",
            "# unset (as in a config written before them) they note until the first `trefoil seal` (D74).",
            'owner_words = "hold"', 'request_screen = "hold"', 'handoff_order = "hold"']
    out += ["# Tasks name their folder with --task-dir DIR; add new work stashed (`pueue add --stashed`).",
            "", "[governor.groups]  # pueue group -> lane; a group not listed here is never touched"]
    if findings.queue_note:
        out.append(f"# {_plain(findings.queue_note)}")
    for name in sorted(groups):
        group = groups[name]
        key = _key(name)
        lane = chosen.get(name)
        if lane:
            out.append(f"{key} = {_string(lane)}  # {_plain(group.describe())}")
        elif name in chosen:
            out.append(f"# {key}: left ungoverned, as you chose; {_plain(group.describe())}")
        elif group.guess:
            out.append(f"# {key} = {_string(group.guess)}  # a guess ({_plain(group.guess_why)}): "
                       f"remove the first # to govern it; {_plain(group.describe())}")
        else:
            out.append(f"# {key}: not governed; add {key} = \"<lane>\" to govern it; {_plain(group.describe())}")
    out += ["", "[entropy]  # how much of the owner's request a brief still carries (docs/CREW.md section 5)",
            'check = "hold"  # set here for the same reason as owner_words above (D74)']
    return "\n".join(out) + "\n"


def _key(name: str) -> str:
    return name if _BARE_KEY.match(name) else _string(name)


def _string(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)  # a JSON string is a valid TOML basic string


def _plain(text: str | None) -> str:
    """Text safe inside a one-line comment."""
    return _CONTROL.sub(" ", str(text or ""))
