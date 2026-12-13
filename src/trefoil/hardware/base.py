"""The hardware backend seam: one small interface that every OS or GPU vendor implements."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class GpuReading:
    index: int
    name: str
    vram_used_mb: float
    vram_total_mb: float
    temperature_c: float | None = None
    power_w: float | None = None

    @property
    def vram_percent(self) -> float:
        if self.vram_total_mb <= 0:
            return 0.0
        return 100.0 * self.vram_used_mb / self.vram_total_mb


@dataclass(frozen=True)
class HardwareReading:
    cpu_percent: float
    ram_used_mb: float
    ram_total_mb: float
    gpus: tuple[GpuReading, ...] = ()
    gpu_note: str = ""  # why ``gpus`` is empty, when it is

    @property
    def ram_percent(self) -> float:
        if self.ram_total_mb <= 0:
            return 0.0
        return 100.0 * self.ram_used_mb / self.ram_total_mb


class HardwareBackend(Protocol):
    """Reads the machine. Implementations must never change anything on it."""

    name: str

    def read(self) -> HardwareReading: ...
