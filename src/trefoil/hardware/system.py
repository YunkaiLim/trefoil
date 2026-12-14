"""The default backend: psutil for CPU, RAM and disk, and a chosen probe for NVIDIA GPUs."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import psutil

from trefoil.hardware.averager import CpuAverager
from trefoil.hardware.base import GpuProbe, GpuReading, HardwareReading
from trefoil.hardware.nvml import NvmlProbe
from trefoil.hardware.nvsmi import NvidiaSmiProbe

if TYPE_CHECKING:
    from trefoil.config import Config

_MB = 1024 * 1024


class NoGpuProbe:
    """Used when ``[hardware] gpu_probe = "none"``: GPU checks are skipped, and say so."""

    def read(self) -> tuple[tuple[GpuReading, ...], str]:
        return (), 'GPU readings switched off ([hardware] gpu_probe = "none")'


def gpu_probe_for(name: str) -> GpuProbe:
    """The probe named by ``[hardware] gpu_probe``: ``nvml``, ``nvidia-smi`` or ``none``."""
    probes = {"nvml": NvmlProbe, "nvidia-smi": NvidiaSmiProbe, "none": NoGpuProbe}
    if name not in probes:
        raise ValueError(f"unknown GPU probe {name!r}; expected one of {', '.join(probes)}")
    return probes[name]()


class SystemBackend:
    name = "system"

    def __init__(
        self,
        gpu_probe: GpuProbe | None = None,
        cpu_interval: float = 0.2,
        cpu_samples: int = 1,
        disk_path: str | os.PathLike[str] | None = None,
        cpu: CpuAverager | None = None,
    ):
        """``cpu_samples`` readings are averaged into ``cpu_avg_percent``. Free disk space
        is read at ``disk_path``; without one it is not read."""
        self._gpu_probe = gpu_probe or NvmlProbe()
        self._cpu = cpu or CpuAverager(cpu_samples, interval=cpu_interval)
        self._disk_path = disk_path

    @classmethod
    def from_config(cls, config: Config, **kwargs) -> SystemBackend:
        """The backend ``[hardware]`` asks for: its GPU probe, CPU averaging and disk path."""
        settings = config.hardware
        kwargs.setdefault("gpu_probe", gpu_probe_for(settings.gpu_probe))
        kwargs.setdefault("cpu_samples", settings.cpu_samples)
        kwargs.setdefault("disk_path", config.disk_path)
        return cls(**kwargs)

    @property
    def gpu_probe(self) -> GpuProbe:
        return self._gpu_probe

    def read(self) -> HardwareReading:
        memory = psutil.virtual_memory()
        gpus, note = self._gpu_probe.read()
        cpu = self._cpu.sample()
        return HardwareReading(
            cpu_percent=float(cpu),
            ram_used_mb=float(memory.total - memory.available) / _MB,
            ram_total_mb=float(memory.total) / _MB,
            gpus=gpus,
            gpu_note=note,
            disk_free_mb=self._disk_free_mb(),
            cpu_avg_percent=self._cpu.average,
        )

    def _disk_free_mb(self) -> float | None:
        if self._disk_path is None:
            return None
        try:
            return float(psutil.disk_usage(os.fspath(self._disk_path)).free) / _MB
        except (OSError, ValueError):
            return None
