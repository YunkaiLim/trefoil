"""AMD readings through the ``rocm-smi`` command that ships with ROCm.

Chosen with ``[hardware] gpu_probe = "rocm-smi"`` (or found by ``"auto"``). It works
like the ``nvidia-smi`` probe: one query, every failure becomes a note, readings a
card does not report become ``None``. It only queries; it never changes a GPU setting.

``rocm-smi --json`` prints one object per card, keyed ``card0``, ``card1``...; the
field names differ between ROCm releases and card families, so the parser matches
them by meaning (``VRAM Total Used Memory (B)``, an edge or junction temperature,
an average or current graphics package power, ``GPU use (%)``) rather than by one
exact spelling.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections.abc import Callable, Mapping
from typing import Any

from trefoil.hardware.base import GpuReading
from trefoil.hardware.tool import run_tool

QUERY_ARGS = ("--showproductname", "--showmeminfo", "vram", "--showtemp", "--showpower", "--showuse", "--json")
_MB = 1024 * 1024
_CARD = re.compile(r"card(\d+)$", re.IGNORECASE)
# temperature sensors in order of preference: edge is what most tools show, junction is the hot spot
_TEMPERATURE_SENSORS = ("edge", "junction", "memory")


class RocmSmiProbe:
    """Returns ``(gpus, note)`` like ``NvidiaSmiProbe``.

    ``run`` has the signature of ``subprocess.run``; tests pass a fake that returns canned JSON.
    """

    def __init__(self, run: Callable[..., Any] = subprocess.run, exe: str = "rocm-smi", timeout_s: float = 10.0):
        self._run = run
        self.exe = exe
        self.timeout_s = timeout_s

    @property
    def argv(self) -> list[str]:
        return [self.exe, *QUERY_ARGS]

    def read(self) -> tuple[tuple[GpuReading, ...], str]:
        stdout, note = run_tool(self._run, self.argv, timeout_s=self.timeout_s, missing_hint="is ROCm installed?")
        if stdout is None:
            return (), note
        return parse_json_output(stdout)


def parse_json_output(text: str) -> tuple[tuple[GpuReading, ...], str]:
    """Parse ``rocm-smi ... --json``.

    Lines rocm-smi prints before the JSON (warnings about locks or missing sensors) are
    skipped. A card without a usable VRAM reading is left out and named in the note.
    Keys that are not ``cardN`` (``system`` in some releases) are ignored.
    """
    data, problem = _load(text)
    if data is None:
        return (), f"rocm-smi reports no GPUs ({problem})"
    gpus: list[GpuReading] = []
    skipped: list[str] = []
    cards = sorted(
        ((int(match.group(1)), key) for key in data if (match := _CARD.match(str(key).strip()))),
        key=lambda item: item[0],
    )
    for index, key in cards:
        fields = data[key]
        if not isinstance(fields, Mapping):
            skipped.append(f"{key} has no readings")
            continue
        used = _bytes_to_mb(_field(fields, "vram total used memory (b)"))
        total = _bytes_to_mb(_field(fields, "vram total memory (b)"))
        if used is None or total is None:
            skipped.append(f"{key} has no usable VRAM reading")
            continue
        gpus.append(
            GpuReading(
                index=index,
                name=_name(fields) or f"AMD GPU {index}",
                vram_used_mb=used,
                vram_total_mb=total,
                temperature_c=_temperature(fields),
                power_w=_power(fields),
                utilization_percent=_number(_field(fields, "gpu use (%)")),
            )
        )
    note = "; ".join(skipped)
    if not gpus:
        return (), "rocm-smi reports no GPUs" + (f" ({note})" if note else "")
    return tuple(gpus), note


def _load(text: str) -> tuple[dict[str, Any] | None, str]:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        return None, f"no JSON in its output: {line}" if line else "empty output"
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        return None, f"unreadable JSON: {exc.msg} at character {exc.pos}"
    if not isinstance(data, dict):
        return None, "unexpected JSON shape"
    return data, ""


def _field(fields: Mapping[str, Any], wanted: str) -> Any:
    """The value of the key that equals ``wanted`` ignoring case and spacing."""
    for key, value in fields.items():
        if _norm(key) == wanted:
            return value
    return None


def _norm(key: Any) -> str:
    return " ".join(str(key).lower().split())


def _name(fields: Mapping[str, Any]) -> str:
    for wanted in ("card series", "card model", "card sku"):
        value = _text(_field(fields, wanted))
        # a model or SKU that is only a hex device id says nothing to a person
        if value and not re.fullmatch(r"0x[0-9a-f]+", value, re.IGNORECASE):
            return value
    return ""


def _temperature(fields: Mapping[str, Any]) -> float | None:
    for sensor in _TEMPERATURE_SENSORS:
        value = _number(_field(fields, f"temperature (sensor {sensor}) (c)"))
        if value is not None:
            return value
    return None


def _power(fields: Mapping[str, Any]) -> float | None:
    """The package power now: "Average ..." on older releases, "Current Socket ..." on newer ones.

    "Max Graphics Package Power" is the cap, not a reading, and is never used.
    """
    candidates = [(key, value) for key, value in fields.items() if "graphics package power" in _norm(key)]
    for prefix in ("average", "current"):
        for key, value in candidates:
            if _norm(key).startswith(prefix):
                number = _number(value)
                if number is not None:
                    return number
    return None


def _text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if _is_missing(text) else text


def _is_missing(text: str) -> bool:
    return not text or text.startswith("[") or text.upper() in {"N/A", "NOT SUPPORTED", "UNSUPPORTED", "NONE"}


def _number(value: Any) -> float | None:
    """``None`` for the markers rocm-smi prints instead of a reading (``N/A``, an empty string)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip().rstrip("%").strip()
        if _is_missing(text):
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    return number if math.isfinite(number) else None


def _bytes_to_mb(value: Any) -> float | None:
    number = _number(value)
    return None if number is None or number < 0 else number / _MB
