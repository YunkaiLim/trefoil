"""A short history of hardware readings, for the trend on the status page.

``RecordingBackend`` wraps any backend: every reading it passes on is also appended,
as one JSON line, to ``<state_dir>/hardware.jsonl``. The file only grows by one small
line per governor tick and is cut back to the last ``keep_hours`` once it passes
``max_bytes``. Writing never raises: a full disk must not stop a tick.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trefoil.hardware.base import HardwareBackend, HardwareReading
from trefoil.timeutil import Clock, from_iso, to_iso, utcnow

HISTORY_FILE = "hardware.jsonl"
KEEP_HOURS = 48.0
MAX_BYTES = 2 * 1024 * 1024  # about 12 000 readings, 4 days at one tick every 30 s
READ_LIMIT = 4 * 1024 * 1024  # bytes read from the end of the file


@dataclass(frozen=True)
class Sample:
    """One stored reading. ``vram_used_mb`` and ``vram_total_mb`` are those of the GPU
    with the most VRAM in use, the one a VRAM limit stops first; ``None`` without a GPU."""

    at: datetime
    cpu_percent: float | None
    cpu_avg_percent: float | None
    ram_free_mb: float | None
    ram_total_mb: float | None
    vram_used_mb: float | None = None
    vram_total_mb: float | None = None
    gpu_count: int = 0

    @property
    def cpu(self) -> float | None:
        """The averaged CPU when the backend gave one, else the single sample."""
        return self.cpu_avg_percent if self.cpu_avg_percent is not None else self.cpu_percent

    def to_dict(self) -> dict[str, Any]:
        return {
            "at": to_iso(self.at),
            "cpu_percent": _round(self.cpu_percent),
            "cpu_avg_percent": _round(self.cpu_avg_percent),
            "ram_free_mb": _round(self.ram_free_mb),
            "ram_total_mb": _round(self.ram_total_mb),
            "vram_used_mb": _round(self.vram_used_mb),
            "vram_total_mb": _round(self.vram_total_mb),
            "gpu_count": self.gpu_count,
        }

    @classmethod
    def from_reading(cls, reading: HardwareReading, at: datetime) -> Sample:
        busiest = max(reading.gpus, key=lambda gpu: gpu.vram_used_mb, default=None)
        return cls(
            at=at,
            cpu_percent=_number(reading.cpu_percent),
            cpu_avg_percent=_number(reading.cpu_avg_percent),
            ram_free_mb=_number(reading.ram_free_mb),
            ram_total_mb=_number(reading.ram_total_mb),
            vram_used_mb=_number(busiest.vram_used_mb) if busiest else None,
            vram_total_mb=_number(busiest.vram_total_mb) if busiest else None,
            gpu_count=len(reading.gpus),
        )

    @classmethod
    def from_dict(cls, data: Any) -> Sample | None:
        """``None`` for a line that is not a readable sample."""
        if not isinstance(data, dict) or not isinstance(data.get("at"), str):
            return None
        try:
            at = from_iso(data["at"])
        except ValueError:
            return None
        count = data.get("gpu_count", 0)
        return cls(
            at=at,
            cpu_percent=_number(data.get("cpu_percent")),
            cpu_avg_percent=_number(data.get("cpu_avg_percent")),
            ram_free_mb=_number(data.get("ram_free_mb")),
            ram_total_mb=_number(data.get("ram_total_mb")),
            vram_used_mb=_number(data.get("vram_used_mb")),
            vram_total_mb=_number(data.get("vram_total_mb")),
            gpu_count=count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else 0,
        )


class HardwareHistory:
    def __init__(self, path: Path, clock: Clock = utcnow, keep_hours: float = KEEP_HOURS, max_bytes: int = MAX_BYTES):
        self.path = Path(path)
        self.clock = clock
        self.keep_hours = keep_hours
        self.max_bytes = max_bytes

    def append(self, reading: HardwareReading) -> bool:
        """Store one reading. Returns False when it could not be written."""
        try:
            line = json.dumps(Sample.from_reading(reading, self.clock()).to_dict(), ensure_ascii=True) + "\n"
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(line)
            if self.path.stat().st_size > self.max_bytes:
                self._trim()
            return True
        except (OSError, ValueError, TypeError):
            return False

    def _trim(self) -> None:
        """Keep the last ``keep_hours``; replace the file in one step."""
        cutoff = self.clock() - timedelta(hours=self.keep_hours)
        kept = [sample for sample in load_samples(self.path, limit=self.max_bytes) if sample.at >= cutoff]
        temporary = self.path.with_name(self.path.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            for sample in kept:
                stream.write(json.dumps(sample.to_dict(), ensure_ascii=True) + "\n")
        os.replace(temporary, self.path)


class RecordingBackend:
    """A backend that passes every reading on unchanged and stores it in a history."""

    def __init__(self, backend: HardwareBackend, history: HardwareHistory):
        self.backend = backend
        self.history = history
        self.name = getattr(backend, "name", type(backend).__name__)

    def read(self) -> HardwareReading:
        reading = self.backend.read()  # a failed reading raises as before and stores nothing
        self.history.append(reading)
        return reading


def load_samples(path: Path, since: datetime | None = None, limit: int = READ_LIMIT) -> list[Sample]:
    """The readable samples in time order, from the newest ``limit`` bytes of the file."""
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
    samples = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            sample = Sample.from_dict(json.loads(line))
        except ValueError:
            continue
        if sample is not None and (since is None or sample.at >= since):
            samples.append(sample)
    samples.sort(key=lambda sample: sample.at)
    return samples


def history_path(state_dir: Path) -> Path:
    return Path(state_dir) / HISTORY_FILE


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


__all__ = ["HISTORY_FILE", "HardwareHistory", "RecordingBackend", "Sample", "history_path", "load_samples"]
