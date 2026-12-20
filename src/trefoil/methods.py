"""Choose how to make a 3D asset or a video from measured hardware ceilings (G5).

``suggest(kind, need, hardware, table)`` scores every production method of one kind
and returns them best first, each with the reasons behind its score. Nothing here
starts work or spends credits: the result is advice for the commander or the owner.

The rules are deliberately few and visible:

* **Hardware ceilings.** A local method needs enough total VRAM, total RAM and free
  disk. Below a ceiling the method is ruled out (score 0, with the numbers). When the
  ceiling fits but the GPU or RAM is busy right now, the method loses a little and
  the reason says it would have to wait.
* **Need.** ``role`` (``hero`` or ``background``), ``count``, ``deadline_hours``,
  ``rig``, ``style``, ``credit_budget`` and ``parts_available`` move the score up or
  down, each with a reason.
* **Credits.** A paid method whose total credits exceed the budget is ruled out.

Defaults live in ``DEFAULT_METHODS``. The ``[methods]`` table changes or adds
methods; ``enabled = false`` drops one.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from trefoil.config import load_extension_table
from trefoil.hardware.base import HardwareReading

KINDS = ("3d", "video")
ROLES = ("hero", "background")
NEED_KEYS = ("role", "count", "deadline_hours", "rig", "style", "credit_budget", "parts_available")
MIN_SCORE, MAX_SCORE = 0.01, 1.0  # a feasible method never scores 0; 0 means ruled out


class MethodsError(ValueError):
    """Raised with every problem found in a need or in the ``[methods]`` table."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class MethodSpec:
    """One way to produce an asset or a clip."""

    name: str
    kind: str  # "3d" or "video"
    summary: str = ""
    local: bool = True  # runs on this machine, so the hardware ceilings apply
    min_vram_mb: float = 0.0  # total VRAM of the largest GPU
    min_ram_mb: float = 0.0  # total RAM
    min_disk_mb: float = 0.0  # free disk where the project lives
    credits_per_item: float = 0.0  # paid credits per asset or clip
    minutes_per_item: float = 30.0  # rough wall-clock time per item
    quality: int = 2  # 1 = fine for background, 3 = hero quality
    rig: bool = False  # can deliver a rig (3D only)
    styles: tuple[str, ...] = ()  # styles it is good at; empty = no preference
    needs_parts: bool = False  # builds from an existing parts library
    base: float = 0.5  # starting score, for tie-breaks between equal methods
    enabled: bool = True


DEFAULT_METHODS: Mapping[str, tuple[MethodSpec, ...]] = MappingProxyType({
    "3d": (
        MethodSpec("ai-3d-service", "3d", "an online image-to-3D service", local=False, credits_per_item=40.0,
                   minutes_per_item=20.0, quality=2, rig=True, styles=("stylized", "organic", "character"), base=0.55),
        MethodSpec("pro-modeling", "3d", "manual or professional modeling in a 3D package", min_vram_mb=2048.0,
                   min_ram_mb=8192.0, min_disk_mb=2048.0, minutes_per_item=480.0, quality=3, rig=True,
                   styles=("hard-surface", "realistic", "character"), base=0.5),
        MethodSpec("local-kitbash", "3d", "assembling from existing parts on this machine", min_vram_mb=2048.0,
                   min_ram_mb=8192.0, min_disk_mb=1024.0, minutes_per_item=45.0, quality=1, rig=False,
                   styles=("hard-surface", "architecture", "props"), needs_parts=True, base=0.5),
    ),
    "video": (
        MethodSpec("code-or-engine-capture", "video", "rendering from code or capturing a game engine",
                   min_vram_mb=4096.0, min_ram_mb=16384.0, min_disk_mb=10240.0, minutes_per_item=60.0, quality=2,
                   styles=("gameplay", "ui", "motion-graphics", "stylized", "diagram"), base=0.55),
        MethodSpec("online-diffusion", "video", "an online video diffusion service", local=False,
                   credits_per_item=20.0, minutes_per_item=10.0, quality=3,
                   styles=("realistic", "cinematic", "live-action"), base=0.5),
        MethodSpec("local-model", "video", "a video diffusion model on this machine", min_vram_mb=16384.0,
                   min_ram_mb=32768.0, min_disk_mb=40960.0, minutes_per_item=45.0, quality=2,
                   styles=("stylized", "cinematic"), base=0.45),
    ),
})


@dataclass(frozen=True)
class MethodTable:
    """Methods per kind plus a default credit budget (None = no budget set)."""

    methods: Mapping[str, tuple[MethodSpec, ...]] = field(default_factory=lambda: DEFAULT_METHODS)  # a mappingproxy is unhashable on 3.11
    credit_budget: float | None = None

    def for_kind(self, kind: str) -> tuple[MethodSpec, ...]:
        return tuple(spec for spec in self.methods.get(kind, ()) if spec.enabled)


@dataclass(frozen=True)
class MethodChoice:
    method: str
    score: float  # 0..1; 0 means ruled out
    reasons: tuple[str, ...]  # never empty
    feasible: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"method": self.method, "score": self.score, "feasible": self.feasible, "reasons": list(self.reasons)}


@dataclass(frozen=True)
class Ceilings:
    """What the machine can hold, read from one hardware reading."""

    vram_total_mb: float | None  # largest GPU; None without a GPU reading
    vram_free_mb: float | None  # free VRAM on the GPU with the most free
    ram_total_mb: float
    ram_free_mb: float
    disk_free_mb: float | None
    gpu_note: str = ""

    @classmethod
    def of(cls, reading: HardwareReading) -> "Ceilings":
        gpus = reading.gpus
        return cls(
            vram_total_mb=max((gpu.vram_total_mb for gpu in gpus), default=None),
            vram_free_mb=max((gpu.vram_free_mb for gpu in gpus), default=None),
            ram_total_mb=reading.ram_total_mb,
            ram_free_mb=reading.ram_free_mb,
            disk_free_mb=reading.disk_free_mb,
            gpu_note=reading.gpu_note,
        )

    def describe(self) -> str:
        vram = ("no GPU reading" + (f" ({self.gpu_note})" if self.gpu_note else "")) if self.vram_total_mb is None \
            else f"VRAM {self.vram_free_mb:.0f}/{self.vram_total_mb:.0f} MB free"
        disk = "disk not measured" if self.disk_free_mb is None else f"disk {self.disk_free_mb:.0f} MB free"
        return f"{vram}, RAM {self.ram_free_mb:.0f}/{self.ram_total_mb:.0f} MB free, {disk}"


def suggest(
    kind: str,
    need: Mapping[str, Any],
    hardware: HardwareReading,
    table: MethodTable | Mapping[str, Any] | None = None,
) -> list[MethodChoice]:
    """Score every enabled method of ``kind`` for ``need`` on this hardware: feasible
    methods first, best score first, then the ruled-out ones with why.

    Raises ``MethodsError`` listing every problem with ``kind``, ``need`` or ``table``."""
    if table is None:
        table = MethodTable()
    elif not isinstance(table, MethodTable):
        table = load_table(table)
    problems: list[str] = []
    if kind not in KINDS:
        problems.append(f"kind must be one of {', '.join(KINDS)} (got {kind!r})")
    checked = _check_need(need, kind, problems)
    if problems:
        raise MethodsError(problems)
    if checked.get("credit_budget") is None and table.credit_budget is not None:
        checked["credit_budget"] = table.credit_budget
    ceilings = Ceilings.of(hardware)
    choices = [_score(spec, checked, ceilings) for spec in table.for_kind(kind)]
    choices.sort(key=lambda choice: (not choice.feasible, -choice.score, choice.method))
    return choices


def load_table(raw: Mapping[str, Any]) -> MethodTable:
    """Validate a raw ``[methods]`` table and merge it over the defaults.

    ``credit_budget`` sets the default budget. ``[methods.<kind>.<name>]`` changes a
    default method or adds one; every ``MethodSpec`` field except ``name`` and ``kind``
    may be set. Raises ``MethodsError`` listing every problem."""
    problems: list[str] = []
    if not isinstance(raw, Mapping):
        raise MethodsError(["[methods] must be a table"])
    budget = raw.get("credit_budget")
    if budget is not None and (not _is_number(budget) or not math.isfinite(budget) or budget < 0):
        problems.append("[methods] credit_budget must be a number of 0 or more")
        budget = None
    for key in raw:
        if key != "credit_budget" and key not in KINDS:
            problems.append(f"[methods] unknown key {key!r} (kinds: {', '.join(KINDS)})")
    methods = {kind: {spec.name: spec for spec in specs} for kind, specs in DEFAULT_METHODS.items()}
    for kind in KINDS:
        entries = raw.get(kind, {})
        if not isinstance(entries, Mapping):
            problems.append(f"[methods.{kind}] must be a table of methods")
            continue
        for name, values in entries.items():
            where = f"[methods.{kind}.{name}]"
            if not isinstance(values, Mapping):
                problems.append(f"{where} must be a table")
                continue
            current = methods[kind].get(name, MethodSpec(name=name, kind=kind))
            spec = _spec_from(current, values, where, problems)
            if spec is not None:
                methods[kind][name] = spec
    if problems:
        raise MethodsError(problems)
    return MethodTable(
        methods=MappingProxyType({kind: tuple(specs.values()) for kind, specs in methods.items()}),
        credit_budget=None if budget is None else float(budget),
    )


# --- scoring -----------------------------------------------------------------------


def _score(spec: MethodSpec, need: Mapping[str, Any], ceilings: Ceilings) -> MethodChoice:
    reasons: list[str] = [f"{spec.name}: {spec.summary}" if spec.summary else spec.name]
    blockers: list[str] = []
    score = spec.base
    count = need.get("count", 1)

    if spec.local:
        _ceiling(blockers, reasons, "VRAM", spec.min_vram_mb, ceilings.vram_total_mb, "largest GPU has")
        _ceiling(blockers, reasons, "RAM", spec.min_ram_mb, ceilings.ram_total_mb, "machine has")
        if spec.min_disk_mb > 0:
            if ceilings.disk_free_mb is None:
                reasons.append(f"needs {spec.min_disk_mb:.0f} MB free disk; disk not measured")
            elif ceilings.disk_free_mb < spec.min_disk_mb:
                blockers.append(f"needs {spec.min_disk_mb:.0f} MB free disk, {ceilings.disk_free_mb:.0f} MB free")
        if not blockers:
            busy = []
            if spec.min_vram_mb > 0 and ceilings.vram_free_mb is not None and ceilings.vram_free_mb < spec.min_vram_mb:
                busy.append(f"only {ceilings.vram_free_mb:.0f} MB VRAM free now")
            if spec.min_ram_mb > 0 and ceilings.ram_free_mb < spec.min_ram_mb:
                busy.append(f"only {ceilings.ram_free_mb:.0f} MB RAM free now")
            if busy:
                score -= 0.1
                reasons.append("; ".join(busy) + ": it would wait for running work (-0.10)")
    else:
        reasons.append("runs online, so local VRAM, RAM and disk do not limit it")

    role = need.get("role")
    if role == "hero":
        delta = 0.15 * (spec.quality - 2)
        score += delta
        reasons.append(f"hero asset and quality {spec.quality}/3 ({delta:+.2f})")
    elif role == "background":
        fast = spec.minutes_per_item <= 60
        delta = 0.15 if fast else -0.1
        score += delta
        reasons.append(f"background asset, about {spec.minutes_per_item:g} min per item "
                       f"{'is quick enough' if fast else 'is slow for it'} ({delta:+.2f})")

    deadline = need.get("deadline_hours")
    hours = count * spec.minutes_per_item / 60.0
    if deadline is not None:
        if hours > deadline:
            score -= 0.3
            reasons.append(f"about {hours:.1f} h for {count} item(s) misses the {deadline:g} h deadline (-0.30)")
        else:
            reasons.append(f"about {hours:.1f} h for {count} item(s) fits the {deadline:g} h deadline")
    elif count > 1:
        reasons.append(f"about {hours:.1f} h for {count} items")

    if need.get("rig"):
        if spec.rig:
            score += 0.1
            reasons.append("can deliver the rig that is needed (+0.10)")
        else:
            score -= 0.3
            reasons.append("cannot deliver the rig that is needed (-0.30)")

    style = need.get("style")
    if style and spec.styles:
        if style in spec.styles:
            score += 0.1
            reasons.append(f"good at {style} style (+0.10)")
        else:
            score -= 0.05
            reasons.append(f"not known for {style} style (-0.05)")

    if spec.needs_parts:
        parts = need.get("parts_available")
        if parts is False:
            blockers.append("needs a library of existing parts and none is available")
        elif parts is None:
            score -= 0.1
            reasons.append("needs a library of existing parts; say whether one is available (-0.10)")
        else:
            score += 0.1
            reasons.append("existing parts are available (+0.10)")

    credits = spec.credits_per_item * count
    budget = need.get("credit_budget")
    if credits > 0:
        if budget is None:
            reasons.append(f"costs about {credits:g} credits; no credit budget given")
        elif credits > budget:
            blockers.append(f"costs about {credits:g} credits, over the {budget:g} credit budget")
        else:
            reasons.append(f"costs about {credits:g} of the {budget:g} credit budget")
    else:
        reasons.append("spends no credits")

    if blockers:
        return MethodChoice(spec.name, 0.0, tuple(reasons[:1] + ["ruled out: " + b for b in blockers] + reasons[1:]), False)
    return MethodChoice(spec.name, round(min(MAX_SCORE, max(MIN_SCORE, score)), 2), tuple(reasons))


def _ceiling(blockers: list[str], reasons: list[str], what: str, needed: float, have: float | None, phrase: str) -> None:
    if needed <= 0:
        return
    if have is None:
        blockers.append(f"needs a GPU with {needed:.0f} MB {what}; no GPU reading")
    elif have < needed:
        blockers.append(f"needs {needed:.0f} MB {what}, the {phrase} {have:.0f} MB")
    else:
        reasons.append(f"{what} ceiling fits: needs {needed:.0f} MB, the {phrase} {have:.0f} MB")


# --- validation --------------------------------------------------------------------


def _check_need(need: Any, kind: str, problems: list[str]) -> dict[str, Any]:
    if not isinstance(need, Mapping):
        problems.append("need must be a mapping")
        return {}
    result: dict[str, Any] = {}
    for key in need:
        if key not in NEED_KEYS:
            problems.append(f"need has an unknown key {key!r} (known: {', '.join(NEED_KEYS)})")
    role = need.get("role")
    if role is not None:
        if role not in ROLES:
            problems.append(f"need.role must be one of {', '.join(ROLES)} (got {role!r})")
        else:
            result["role"] = role
    count = need.get("count", 1)
    if type(count) is not int or count < 1:
        problems.append("need.count must be a whole number of 1 or more")
    else:
        result["count"] = count
    for key in ("deadline_hours", "credit_budget"):
        value = need.get(key)
        if value is None:
            continue
        if not _is_number(value) or not math.isfinite(value) or value < 0 or (key == "deadline_hours" and value == 0):
            problems.append(f"need.{key} must be a {'positive number' if key == 'deadline_hours' else 'number of 0 or more'}")
        else:
            result[key] = float(value)
    for key in ("rig", "parts_available"):
        value = need.get(key)
        if value is None:
            continue
        if not isinstance(value, bool):
            problems.append(f"need.{key} must be true or false")
        else:
            result[key] = value
    if need.get("rig") and kind == "video":
        problems.append("need.rig applies to 3d only")
    style = need.get("style")
    if style is not None:
        if not isinstance(style, str) or not style.strip():
            problems.append("need.style must be text")
        else:
            result["style"] = style.strip().lower()
    return result


_FIELD_TYPES = {f.name: f.type for f in fields(MethodSpec)}


def _spec_from(current: MethodSpec, values: Mapping[str, Any], where: str, problems: list[str]) -> MethodSpec | None:
    before = len(problems)
    changes: dict[str, Any] = {}
    for key, value in values.items():
        if key in ("name", "kind") or key not in _FIELD_TYPES:
            problems.append(f"{where} unknown key {key!r}")
        elif key in ("local", "rig", "needs_parts", "enabled"):
            if not isinstance(value, bool):
                problems.append(f"{where} {key} must be true or false")
            else:
                changes[key] = value
        elif key == "quality":
            if type(value) is not int or not 1 <= value <= 3:
                problems.append(f"{where} quality must be 1, 2 or 3")
            else:
                changes[key] = value
        elif key == "summary":
            if not isinstance(value, str):
                problems.append(f"{where} summary must be text")
            else:
                changes[key] = value.strip()
        elif key == "styles":
            if not isinstance(value, list) or not all(isinstance(s, str) and s.strip() for s in value):
                problems.append(f"{where} styles must be a list of names")
            else:
                changes[key] = tuple(s.strip().lower() for s in value)
        elif key == "base":
            if not _is_number(value) or not 0 <= value <= 1:
                problems.append(f"{where} base must be between 0 and 1")
            else:
                changes[key] = float(value)
        else:  # amounts
            positive = key == "minutes_per_item"
            if not _is_number(value) or not math.isfinite(value) or value < 0 or (positive and value == 0):
                problems.append(f"{where} {key} must be a {'positive number' if positive else 'number of 0 or more'}")
            else:
                changes[key] = float(value)
    if len(problems) > before:
        return None
    return replace(current, **changes)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_methods(root: Path) -> MethodTable:
    """Read ``[methods]`` from ``<root>/trefoil.toml`` over the defaults."""
    return load_table(load_extension_table(root, "methods"))
