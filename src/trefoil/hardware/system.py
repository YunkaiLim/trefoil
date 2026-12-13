"""The default backend: psutil for CPU and RAM, NVML for NVIDIA GPUs."""

from __future__ import annotations

import psutil

from trefoil.hardware.base import HardwareReading
from trefoil.hardware.nvml import NvmlProbe

_MB = 1024 * 1024


class SystemBackend:
    name = "system"

    def __init__(self, gpu_probe: NvmlProbe | None = None, cpu_interval: float = 0.2):
        self._gpu_probe = gpu_probe or NvmlProbe()
        self._cpu_interval = cpu_interval

    def read(self) -> HardwareReading:
        memory = psutil.virtual_memory()
        gpus, note = self._gpu_probe.read()
        return HardwareReading(
            cpu_percent=float(psutil.cpu_percent(interval=self._cpu_interval)),
            ram_used_mb=float(memory.total - memory.available) / _MB,
            ram_total_mb=float(memory.total) / _MB,
            gpus=gpus,
            gpu_note=note,
        )
