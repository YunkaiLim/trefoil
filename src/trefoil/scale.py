"""Lane caps that follow free memory: ``[lanes.X.scale]`` bands with hysteresis.

A lane's safe parallelism can depend on free RAM or VRAM. Bands name a cap for a range of the
averaged reading::

    [lanes.codex]
    max_parallel = 2
    scale = [
        { ram_free_mb_below = 12288, cap = 1 },
        { ram_free_mb_at_least = 16384, cap = 2 },
    ]

A band matches when its measure is below (``*_below``) or at least (``*_at_least``) its value.
When several bands match, the lowest cap wins. When none matches (between bands) the current
cap is kept: that gap is the hysteresis. A cap is never above the lane's ``max_parallel``.
Measures: ``ram_free_mb`` and ``vram_free_mb`` (the GPU with the least free VRAM).

Lower fast, raise slow: a lower cap applies at the tick it is decided. A higher cap applies only
after the averaged reading has asked for it on every tick for ``raise_after_s`` seconds (default
600), so a short spike of free memory does not raise it. The table form sets it::

    [lanes.codex.scale]
    bands = [ ... ]
    raise_after_s = 600

This module is pure: the governor averages the readings, keeps the current caps, logs each
change and applies it to the queue group's parallel in run mode.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

MEASURES = {"ram_free_mb": "free RAM", "vram_free_mb": "free VRAM"}
_KEYS = {f"{measure}_{side}": (measure, side) for measure in MEASURES for side in ("below", "at_least")}


@dataclass(frozen=True)
class ScaleBand:
    cap: int
    measure: str  # a key of MEASURES
    side: str  # "below" or "at_least"
    value: float

    def matches(self, readings: Mapping[str, float | None]) -> bool:
        reading = readings.get(self.measure)
        if reading is None:
            return False
        return reading < self.value if self.side == "below" else reading >= self.value

    def describe(self) -> str:
        return f"{MEASURES[self.measure]} {'below' if self.side == 'below' else 'at least'} {self.value:g} MB"


@dataclass(frozen=True)
class ScaleDecision:
    cap: int
    band: ScaleBand | None  # the band that set it, or None when the current cap is kept

    def why(self, readings: Mapping[str, float | None]) -> str:
        if self.band is None:
            return "between bands; the current cap is kept"
        reading = readings.get(self.band.measure)
        return f"averaged {MEASURES[self.band.measure]} {reading:.0f} MB is {self.band.describe().split(' ', 2)[2]}"


DEFAULT_RAISE_AFTER_S = 600.0
MAX_RAISE_AFTER_S = 86400.0


@dataclass(frozen=True)
class LaneScale:
    bands: tuple[ScaleBand, ...]
    max_parallel: int
    raise_after_s: float = DEFAULT_RAISE_AFTER_S  # a higher cap must be asked for this long before it applies

    @property
    def measures(self) -> frozenset[str]:
        return frozenset(band.measure for band in self.bands)

    @property
    def start_cap(self) -> int:
        """The cap before any band has matched: the lowest band cap (the safe side)."""
        return min(band.cap for band in self.bands)

    def decide(self, current: int | None, readings: Mapping[str, float | None]) -> ScaleDecision:
        matching = [band for band in self.bands if band.matches(readings)]
        if not matching:
            return ScaleDecision(min(self.max_parallel, self.start_cap if current is None else current), None)
        band = min(matching, key=lambda item: item.cap)
        return ScaleDecision(min(band.cap, self.max_parallel), band)


def parse_scale(raw: Any, where: str, max_parallel: int | None, problems: list[str]) -> LaneScale | None:
    """``scale = [...]`` (or a ``[lanes.X.scale]`` table with ``bands = [...]`` and an optional
    ``raise_after_s``). Problems are appended."""
    raise_after = DEFAULT_RAISE_AFTER_S
    if isinstance(raw, Mapping):
        unknown = [key for key in raw if key not in ("bands", "raise_after_s")]
        if unknown:
            problems.append(f"{where} unknown key {unknown[0]!r} (use bands = [...] and raise_after_s)")
            return None
        value = raw.get("raise_after_s", DEFAULT_RAISE_AFTER_S)
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                or not 0 <= value <= MAX_RAISE_AFTER_S):
            problems.append(f"{where} raise_after_s must be a number of seconds from 0 to {MAX_RAISE_AFTER_S:.0f}")
            return None
        raise_after = float(value)
        raw = raw.get("bands")
    if not isinstance(raw, list) or not raw:
        problems.append(f"{where} must be a non-empty list of bands such as {{ ram_free_mb_below = 12288, cap = 1 }}")
        return None
    if max_parallel is None:
        problems.append(f"{where} needs max_parallel on the lane: a scaled cap is never above it")
        return None
    before = len(problems)
    bands: list[ScaleBand] = []
    for index, item in enumerate(raw, start=1):
        place = f"{where} band {index}"
        if not isinstance(item, Mapping):
            problems.append(f"{place} must be a table")
            continue
        limits = [key for key in item if key in _KEYS]
        unknown = [key for key in item if key not in _KEYS and key != "cap"]
        if unknown:
            problems.append(f"{place} unknown key {unknown[0]!r} (use one of {', '.join(sorted(_KEYS))} and cap)")
        if len(limits) != 1:
            problems.append(f"{place} needs exactly one of {', '.join(sorted(_KEYS))}")
            continue
        cap, value = item.get("cap"), item[limits[0]]
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
            problems.append(f"{place} cap must be a whole number of 1 or more")
            continue
        if cap > max_parallel:
            problems.append(f"{place} cap {cap} is above the lane's max_parallel {max_parallel}")
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            problems.append(f"{place} {limits[0]} must be a number of MB, 0 or more")
            continue
        measure, side = _KEYS[limits[0]]
        bands.append(ScaleBand(cap, measure, side, float(value)))
    if len(problems) > before:
        return None
    lowest = min(band.cap for band in bands)
    if lowest < max_parallel and not any(band.side == "at_least" for band in bands):
        # the cap starts at the lowest band cap and only an *_at_least band raises it: with none, the lane
        # would stay at that cap however much memory is free
        problems.append(f"{where} has only *_below bands: the cap starts at {lowest} and nothing ever raises it to "
                        f"max_parallel {max_parallel}; add a band such as {{ ram_free_mb_at_least = 16384, "
                        f"cap = {max_parallel} }}")
        return None
    return LaneScale(tuple(bands), max_parallel, raise_after)
