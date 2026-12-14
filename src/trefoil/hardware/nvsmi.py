"""NVIDIA readings through the ``nvidia-smi`` command that ships with the driver.

Use it where the NVML Python bindings are missing or disagree with the driver's
own tool. It only queries; it never changes a GPU setting.
"""

from __future__ import annotations

import math
import subprocess
from collections.abc import Callable
from typing import Any

from trefoil.hardware.base import GpuReading
from trefoil.hardware.tool import run_tool

QUERY_FIELDS = ("index", "name", "memory.used", "memory.total", "temperature.gpu", "power.draw", "utilization.gpu")


class NvidiaSmiProbe:
    """Returns ``(gpus, note)`` like ``NvmlProbe``. Any failure yields no GPUs and a note saying why.

    ``run`` has the signature of ``subprocess.run``; tests pass a fake that returns canned CSV.
    """

    def __init__(self, run: Callable[..., Any] = subprocess.run, exe: str = "nvidia-smi", timeout_s: float = 10.0):
        self._run = run
        self.exe = exe
        self.timeout_s = timeout_s

    @property
    def argv(self) -> list[str]:
        return [self.exe, f"--query-gpu={','.join(QUERY_FIELDS)}", "--format=csv,noheader,nounits"]

    def read(self) -> tuple[tuple[GpuReading, ...], str]:
        stdout, note = run_tool(self._run, self.argv, timeout_s=self.timeout_s, missing_hint="is the NVIDIA driver installed?")
        if stdout is None:
            return (), note
        return parse_query_output(stdout)


def parse_query_output(text: str) -> tuple[tuple[GpuReading, ...], str]:
    """Parse ``--format=csv,noheader,nounits`` lines in ``QUERY_FIELDS`` order.

    Readings the card does not support (``[N/A]``, ``[Not Supported]``) become ``None``.
    A line without a usable index or memory reading is left out and named in the note.
    """
    gpus: list[GpuReading] = []
    skipped: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        raw = line.split(",")
        if len(raw) < len(QUERY_FIELDS):
            skipped.append(f"line {number} has {len(raw)} of {len(QUERY_FIELDS)} fields")
            continue
        # the name is the only text field; keep any commas inside it
        tail = len(QUERY_FIELDS) - 2
        index, name = raw[0].strip(), ",".join(raw[1:-tail]).strip()
        numbers = [part.strip() for part in raw[-tail:]]
        used, total, temperature, power, utilization = (_value(item) for item in numbers)
        if not index.isdigit() or used is None or total is None:
            skipped.append(f"line {number} has no usable index or memory reading")
            continue
        gpus.append(
            GpuReading(
                index=int(index),
                name=name if _value(name, numeric=False) else f"GPU {index}",
                vram_used_mb=used,
                vram_total_mb=total,
                temperature_c=temperature,
                power_w=power,
                utilization_percent=utilization,
            )
        )
    note = "; ".join(skipped)
    if not gpus:
        return (), "nvidia-smi reports no GPUs" + (f" ({note})" if note else "")
    return tuple(gpus), note


def _value(text: str, numeric: bool = True) -> Any:
    """``None`` for the markers nvidia-smi prints instead of a reading."""
    if not text or text.startswith("[") or text.upper() in {"N/A", "NOT SUPPORTED"}:
        return None
    if not numeric:
        return text
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None

