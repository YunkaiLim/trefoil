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
    utilization_percent: float | None = None  # GPU busy share, when the probe reports it

    @property
    def vram_percent(self) -> float:
        if self.vram_total_mb <= 0:
            return 0.0
        return 100.0 * self.vram_used_mb / self.vram_total_mb

    @property
    def vram_free_mb(self) -> float:
        return max(0.0, self.vram_total_mb - self.vram_used_mb)


@dataclass(frozen=True)
class HardwareReading:
    cpu_percent: float
    ram_used_mb: float
    ram_total_mb: float
    gpus: tuple[GpuReading, ...] = ()
    gpu_note: str = ""  # why ``gpus`` is empty, when it is
    disk_free_mb: float | None = None  # free space where the project lives, when read
    cpu_avg_percent: float | None = None  # CPU averaged over recent readings, when the backend keeps them

    @property
    def ram_percent(self) -> float:
        if self.ram_total_mb <= 0:
            return 0.0
        return 100.0 * self.ram_used_mb / self.ram_total_mb

    @property
    def ram_free_mb(self) -> float:
        return max(0.0, self.ram_total_mb - self.ram_used_mb)


class GpuProbe(Protocol):
    """Reads the GPUs. Returns the readings and, when there are none, a note saying why."""

    def read(self) -> tuple[tuple[GpuReading, ...], str]: ...


class HardwareBackend(Protocol):
    """Reads the machine. Implementations must never change anything on it."""

    name: str

    def read(self) -> HardwareReading: ...
