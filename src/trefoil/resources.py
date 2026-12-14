"""Resources a task declares, the capacities they compete for, and whether a task fits now.

A task declares resources as ``kind:value`` strings (``cards.parse_resource``):
``slot:engine`` and ``lock:engine`` name a capacity, ``ram_mb:4000`` and
``vram_mb:6000`` are amounts. Tasks whose slots and locks do not overlap run
together; that is the combination GOVERNOR.md section 3 asks for. Amounts are
checked against the hardware reading, after adding what tasks that started moments
ago will soon use (they are "warming": their load is not visible yet).

``fits`` is pure: every input arrives as a value.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from trefoil.cards import parse_resource
from trefoil.config import Config, ConfigError, Thresholds, load_extension_table
from trefoil.hardware.base import HardwareReading
from trefoil.locks import LockState
from trefoil.scheduler import over_threshold

DEFAULT_SLOTS = {"engine": 1, "browser": 1, "phone": 1, "gpu-heavy": 1}
GPU_SLOT = "gpu-heavy"


@dataclass(frozen=True)
class Demands:
    """What one task needs at the same moment."""

    slots: frozenset[str] = frozenset()
    locks: frozenset[str] = frozenset()
    ram_mb: float = 0.0
    vram_mb: float = 0.0
    gpu: bool = False  # wants a GPU even when no VRAM amount is given

    @property
    def wants_gpu(self) -> bool:
        return self.gpu or self.vram_mb > 0 or GPU_SLOT in self.slots

    @property
    def entries(self) -> tuple[str, ...]:
        """Back to normalized ``kind:value`` strings, slots and locks sorted."""
        items = [f"slot:{name}" for name in sorted(self.slots)] + [f"lock:{name}" for name in sorted(self.locks)]
        for kind, amount in (("ram_mb", self.ram_mb), ("vram_mb", self.vram_mb)):
            if amount > 0:
                items.append(f"{kind}:{int(amount) if float(amount).is_integer() else amount!r}")
        return tuple(items)

    def overlaps(self, other: Demands) -> frozenset[str]:
        """Slots and locks both need, as ``slot:x`` / ``lock:x``."""
        return frozenset({f"slot:{name}" for name in self.slots & other.slots}
                         | {f"lock:{name}" for name in self.locks & other.locks})

    def without_amounts(self) -> Demands:
        """The same slots and locks with no new RAM or VRAM (a paused task already holds its memory)."""
        return Demands(self.slots, self.locks, 0.0, 0.0, self.wants_gpu)


NO_DEMANDS = Demands()


def parse_resources(entries: Iterable[Any]) -> tuple[Demands, tuple[str, ...]]:
    """Parse resource entries. Returns the demands of the valid ones and one problem per bad one."""
    slots: set[str] = set()
    locks: set[str] = set()
    amounts: dict[str, float] = {}
    problems: list[str] = []
    for index, entry in enumerate(entries, start=1):
        try:
            kind, value = parse_resource(entry)
        except ValueError as exc:
            problems.append(f"resource {index}: {exc}")
            continue
        if kind == "slot":
            slots.add(value)
        elif kind == "lock":
            locks.add(value)
        elif kind in amounts:
            problems.append(f"resource {index}: {kind} is given more than once")
        else:
            amounts[kind] = float(value)
    demands = Demands(frozenset(slots), frozenset(locks), amounts.get("ram_mb", 0.0), amounts.get("vram_mb", 0.0))
    return demands, tuple(problems)


def demands_of(entries: Iterable[Any]) -> Demands:
    """Like ``parse_resources`` but raises ``ValueError`` listing every bad entry."""
    demands, problems = parse_resources(entries)
    if problems:
        raise ValueError("; ".join(problems))
    return demands


@dataclass(frozen=True)
class ResourceSettings:
    """The ``[resources]`` table: slot capacities and memory kept free for the desktop."""

    slots: Mapping[str, int] = field(default_factory=lambda: MappingProxyType(dict(DEFAULT_SLOTS)))
    ram_reserve_mb: float = 0.0  # free RAM no task may plan to use
    vram_reserve_mb: float = 0.0  # free VRAM no task may plan to use, on the GPU it lands on
    default_capacity: int = 1  # for a slot the table does not name

    def capacity(self, slot: str) -> int:
        return self.slots.get(slot, self.default_capacity)


def resource_settings_from_table(table: Mapping[str, Any]) -> ResourceSettings:
    """Read ``[resources]``::

        [resources]
        ram_reserve_mb = 4096
        vram_reserve_mb = 1024
        default_capacity = 1
        [resources.slots]
        engine = 1
        browser = 1

    ``[resources.locks]`` belongs to ``locks.lock_specs_from_table``. Raises ``ConfigError``
    listing every problem."""
    if not isinstance(table, Mapping):
        raise ConfigError(["[resources] must be a table"])
    problems: list[str] = []
    for key in table:
        if key not in {"slots", "locks", "ram_reserve_mb", "vram_reserve_mb", "default_capacity"}:
            problems.append(f"[resources] unknown key {key!r}")
    slots = dict(DEFAULT_SLOTS)
    raw_slots = table.get("slots", {})
    if not isinstance(raw_slots, Mapping):
        problems.append("[resources.slots] must be a table of slot = capacity")
        raw_slots = {}
    for name, value in raw_slots.items():
        try:
            parse_resource(f"slot:{name}")
        except ValueError:
            problems.append(f"[resources.slots] {name!r} is not a usable slot name")
            continue
        if not _is_int(value) or value < 0:
            problems.append(f"[resources.slots] {name} must be a whole number of 0 or more")
            continue
        slots[str(name)] = value
    numbers: dict[str, float] = {}
    for key in ("ram_reserve_mb", "vram_reserve_mb"):
        value = table.get(key, 0)
        if not _is_number(value) or not math.isfinite(value) or value < 0:
            problems.append(f"[resources] {key} must be a number of 0 or more")
        else:
            numbers[key] = float(value)
    default = table.get("default_capacity", 1)
    if not _is_int(default) or default < 0:
        problems.append("[resources] default_capacity must be a whole number of 0 or more")
        default = 1
    if problems:
        raise ConfigError(problems)
    return ResourceSettings(slots=MappingProxyType(slots), default_capacity=default, **numbers)


def load_resource_settings(config: Config) -> ResourceSettings:
    return resource_settings_from_table(load_extension_table(config.root, "resources"))


@dataclass(frozen=True)
class Fit:
    ok: bool
    reasons: tuple[str, ...] = ()  # every reason the task does not fit
    notes: tuple[str, ...] = ()  # checks that could not be made


def fits(
    demands: Demands,
    running_demands: Sequence[Demands],
    hardware: HardwareReading | None,
    warming: Sequence[Demands],
    locks: Mapping[str, LockState],
    thresholds: Thresholds,
    *,
    settings: ResourceSettings | None = None,
    members: Collection[str] = (),
    gpu_probe_off: bool = False,
) -> tuple[bool, tuple[str, ...]]:
    """``(ok, reasons)``: can a task with ``demands`` start now? See ``check``."""
    result = check(demands, running_demands, hardware, warming, locks, thresholds, settings=settings, members=members,
                   gpu_probe_off=gpu_probe_off)
    return result.ok, result.reasons


def check(
    demands: Demands,
    running_demands: Sequence[Demands],
    hardware: HardwareReading | None,
    warming: Sequence[Demands],
    locks: Mapping[str, LockState],
    thresholds: Thresholds,
    *,
    settings: ResourceSettings | None = None,
    members: Collection[str] = (),
    gpu_probe_off: bool = False,
) -> Fit:
    """Every reason a task with ``demands`` cannot start now.

    - Slots: running tasks that declared a slot use one unit of its capacity each.
    - Locks: capacity 1. A lock is busy while a running task declared it, or while its
      lock file is held by anyone else. A lock whose owner line names one of ``members``
      (the task's own label or folder name) is the task's own and does not hold it, so a
      task paused while holding a lock can be resumed. Pass ``members`` only for such a
      paused task: for a task that never ran, a lock named after it belongs to someone else.
    - Hardware: readings already past a threshold hold every task (GPU limits only tasks
      that want a GPU). The task's RAM and VRAM plus what ``warming`` tasks will add must
      leave ``max(reserve, absolute minimum)`` free and stay under the VRAM maximum.
    - A task that wants a GPU is held when there is no GPU reading (the probe failed or
      timed out, often because the card is saturated) while a VRAM limit applies to it: a
      VRAM threshold, a VRAM reserve, or its own ``vram_mb``. Only ``gpu_probe_off`` (the
      owner's ``[hardware] gpu_probe = "none"``) or no VRAM limit at all turns this into a note.
    """
    settings = settings or ResourceSettings()
    reasons: list[str] = []
    notes: list[str] = []

    for slot in sorted(demands.slots):
        capacity = settings.capacity(slot)
        used = sum(slot in other.slots for other in running_demands)
        if capacity == 0:
            reasons.append(f"slot {slot} has capacity 0")
        elif used >= capacity:
            reasons.append(f"slot {slot} is full ({used} of {capacity} in use)")

    for name in sorted(demands.locks):
        if any(name in other.locks for other in running_demands):
            reasons.append(f"lock {name} is claimed by a running task")
        state = locks.get(name)
        if state is None:
            notes.append(f"lock {name} has no lock file configured; only declared use is counted")
        elif state.held and not _is_member(state, members):
            reasons.append(state.describe(name))

    if hardware is None:
        notes.append("hardware checks skipped: no reading")
        return Fit(not reasons, tuple(reasons), tuple(notes))

    reasons.extend(over_threshold(hardware, _Limits(thresholds), check_gpu=demands.wants_gpu))  # type: ignore[arg-type]
    if thresholds.disk_free_mb_min and hardware.disk_free_mb is None:
        notes.append("disk check skipped: no free-space reading")

    warm_ram = sum(other.ram_mb for other in warming)
    warm_vram = sum(other.vram_mb for other in warming)

    pending_ram = demands.ram_mb + warm_ram
    warm_note = _warming_note(sum(other.ram_mb > 0 for other in warming))
    if pending_ram > 0 and hardware.ram_total_mb > 0:
        floor = max(settings.ram_reserve_mb, thresholds.ram_free_mb_min)
        left = hardware.ram_free_mb - pending_ram
        if floor > 0 and left < floor:
            reasons.append(f"starting it would leave {left:.0f} MB of free RAM (minimum {floor:.0f} MB){warm_note}")
        elif floor == 0 and left < 0:
            reasons.append(f"it needs {pending_ram:.0f} MB of RAM but {hardware.ram_free_mb:.0f} MB is free{warm_note}")
        if thresholds.ram_percent:
            projected = 100.0 * (hardware.ram_used_mb + pending_ram) / hardware.ram_total_mb
            if projected > thresholds.ram_percent:
                reasons.append(
                    f"starting it would push RAM to {projected:.0f}% (threshold {thresholds.ram_percent:.0f}%){warm_note}"
                )

    if demands.wants_gpu:
        sized = [gpu for gpu in hardware.gpus if gpu.vram_total_mb > 0]
        pending_vram = demands.vram_mb + warm_vram
        warm_note = _warming_note(sum(other.vram_mb > 0 for other in warming))
        if not sized:
            limited = bool(thresholds.gpu_vram_percent or thresholds.gpu_vram_used_mb_max or settings.vram_reserve_mb
                           or demands.vram_mb > 0)
            if gpu_probe_off or not limited:
                notes.append(f"GPU checks skipped: {hardware.gpu_note or 'no GPU readings'}")
            else:
                reasons.append(f"no GPU reading ({hardware.gpu_note or 'no GPU readings'}); the VRAM limits cannot be "
                               f"checked, so GPU work waits")
        elif pending_vram > 0:
            best = max(sized, key=lambda gpu: gpu.vram_free_mb)
            left = best.vram_free_mb - pending_vram
            if left < settings.vram_reserve_mb:
                reasons.append(
                    f"starting it would leave {left:.0f} MB of free VRAM on GPU {best.index} "
                    f"(reserve {settings.vram_reserve_mb:.0f} MB){warm_note}"
                )
            if thresholds.gpu_vram_used_mb_max:
                used = min(gpu.vram_used_mb + pending_vram for gpu in sized)
                if used > thresholds.gpu_vram_used_mb_max:
                    reasons.append(
                        f"starting it would push used VRAM to {used:.0f} MB on the least-loaded GPU "
                        f"(maximum {thresholds.gpu_vram_used_mb_max:.0f} MB){warm_note}"
                    )
            if thresholds.gpu_vram_percent:
                projected = min(100.0 * (gpu.vram_used_mb + pending_vram) / gpu.vram_total_mb for gpu in sized)
                if projected > thresholds.gpu_vram_percent:
                    reasons.append(
                        f"starting it would push VRAM to {projected:.0f}% on the least-loaded GPU "
                        f"(threshold {thresholds.gpu_vram_percent:.0f}%){warm_note}"
                    )
    return Fit(not reasons, tuple(reasons), tuple(notes))


def _warming_note(count: int) -> str:
    if not count:
        return ""
    return f" (including {count} warming task{'s' if count != 1 else ''})"


@dataclass(frozen=True)
class _Limits:
    """``scheduler.over_threshold`` reads only ``config.thresholds``."""

    thresholds: Thresholds


def _is_member(state: LockState, members: Collection[str]) -> bool:
    if not members or not state.owner:
        return False
    tokens = set(state.owner.replace("|", " ").split())
    return any(member and member in tokens for member in members)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
