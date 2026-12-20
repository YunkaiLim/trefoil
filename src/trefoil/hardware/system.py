"""The default backend: psutil for CPU, RAM and disk, and a chosen probe for the GPUs.

On Linux, RAM and CPU fall back to ``/proc/meminfo`` and ``/proc/stat`` when psutil
is not importable or fails, and free disk space falls back to ``shutil.disk_usage``.
psutil is imported on first use, not at import time, so the fallback can work.
"""

from __future__ import annotations

import importlib
import os
import platform
import shutil
from collections.abc import Callable
from types import ModuleType
from typing import TYPE_CHECKING

from trefoil.hardware.averager import CpuAverager
from trefoil.hardware.base import GpuProbe, GpuReading, HardwareReading
from trefoil.hardware.nvml import NvmlProbe
from trefoil.hardware.nvsmi import NvidiaSmiProbe
from trefoil.hardware.procfs import ProcStatCpu, read_meminfo
from trefoil.hardware.rocmsmi import RocmSmiProbe
from trefoil.hardware.select import none_note

if TYPE_CHECKING:
    from trefoil.config import Config

_MB = 1024 * 1024


class NoGpuProbe:
    """Used when ``[hardware] gpu_probe = "none"``: GPU checks are skipped, and say so."""

    def __init__(self, note: str = 'GPU readings switched off ([hardware] gpu_probe = "none")'):
        self.note = note

    def read(self) -> tuple[tuple[GpuReading, ...], str]:
        return (), self.note


def gpu_probe_for(name: str, system: str | None = None) -> GpuProbe:
    """The probe named by ``[hardware] gpu_probe`` once ``auto`` is resolved:
    ``nvml``, ``nvidia-smi``, ``rocm-smi`` or ``none``."""
    if name == "none":
        return NoGpuProbe(none_note(system))
    probes = {"nvml": NvmlProbe, "nvidia-smi": NvidiaSmiProbe, "rocm-smi": RocmSmiProbe}
    if name not in probes:
        raise ValueError(f"unknown GPU probe {name!r}; expected one of {', '.join([*probes, 'none'])}")
    return probes[name]()


def import_psutil() -> ModuleType:
    """psutil, imported on first use. Raises ``ImportError`` when it is not installed."""
    return importlib.import_module("psutil")


class SystemBackend:
    name = "system"

    def __init__(
        self,
        gpu_probe: GpuProbe | None = None,
        cpu_interval: float = 0.2,
        cpu_samples: int = 1,
        disk_path: str | os.PathLike[str] | None = None,
        cpu: CpuAverager | None = None,
        psutil_loader: Callable[[], ModuleType] = import_psutil,
        system: str | None = None,
        meminfo: Callable[[], tuple[float, float]] = read_meminfo,
        proc_cpu: Callable[[float | None], float] | None = None,
    ):
        """``cpu_samples`` readings are averaged into ``cpu_avg_percent``. Free disk space
        is read at ``disk_path``; without one it is not read.

        ``psutil_loader``, ``system`` (``platform.system()``), ``meminfo`` and ``proc_cpu``
        are seams for tests of the Linux ``/proc`` fallback."""
        self._gpu_probe = gpu_probe or NvmlProbe()
        self._psutil_loader = psutil_loader
        self._system = system if system is not None else platform.system()
        self._meminfo = meminfo
        self._proc_cpu = proc_cpu
        self._cpu_source: Callable[[float | None], float] | None = None
        self._cpu = cpu or CpuAverager(cpu_samples, interval=cpu_interval, sample_cpu=self._sample_cpu)
        self._disk_path = disk_path
        self.memory_source = ""  # where the last RAM reading came from, for ``trefoil doctor``
        self.cpu_source = ""  # the same for CPU, once a sample was taken

    @classmethod
    def from_config(cls, config: Config, **kwargs) -> SystemBackend:
        """The backend ``[hardware]`` asks for: its GPU probe, CPU averaging and disk path."""
        settings = config.hardware
        kwargs.setdefault("gpu_probe", gpu_probe_for(settings.gpu_probe, kwargs.get("system")))
        kwargs.setdefault("cpu_samples", settings.cpu_samples)
        kwargs.setdefault("disk_path", config.disk_path)
        return cls(**kwargs)

    @property
    def gpu_probe(self) -> GpuProbe:
        return self._gpu_probe

    def read(self) -> HardwareReading:
        used_mb, total_mb = self._memory()
        gpus, note = self._gpu_probe.read()
        cpu = self._cpu.sample()
        return HardwareReading(
            cpu_percent=float(cpu),
            ram_used_mb=used_mb,
            ram_total_mb=total_mb,
            gpus=gpus,
            gpu_note=note,
            disk_free_mb=self._disk_free_mb(),
            cpu_avg_percent=self._cpu.average,
        )

    def _psutil(self) -> tuple[ModuleType | None, str]:
        try:
            return self._psutil_loader(), ""
        except Exception as exc:  # ImportError, or a broken build of psutil
            return None, f"psutil not importable: {exc}"

    def _memory(self) -> tuple[float, float]:
        """``(used_mb, total_mb)``; used is total minus what a new program could still get."""
        psutil, problem = self._psutil()
        if psutil is not None:
            try:
                memory = psutil.virtual_memory()
                self.memory_source = "psutil"
                return float(memory.total - memory.available) / _MB, float(memory.total) / _MB
            except Exception as exc:
                problem = f"psutil could not read memory: {exc}"
        if self._system != "Linux":
            raise RuntimeError(f"{problem}; there is no RAM fallback on {self._system or 'this system'}")
        total, available = self._meminfo()
        self.memory_source = f"/proc/meminfo ({problem})"
        return total - available, total

    def _sample_cpu(self, interval: float | None) -> float:
        """``psutil.cpu_percent``, else ``/proc/stat`` on Linux; chosen at the first sample."""
        if self._cpu_source is None:
            psutil, problem = self._psutil()
            if psutil is not None:
                self._cpu_source, self.cpu_source = psutil.cpu_percent, "psutil"
            elif self._system == "Linux":
                self._cpu_source = self._proc_cpu or ProcStatCpu()
                self.cpu_source = f"/proc/stat ({problem})"
            else:
                raise RuntimeError(f"{problem}; there is no CPU fallback on {self._system or 'this system'}")
        return self._cpu_source(interval)

    def _disk_free_mb(self) -> float | None:
        if self._disk_path is None:
            return None
        psutil, _ = self._psutil()
        try:
            if psutil is not None:
                return float(psutil.disk_usage(os.fspath(self._disk_path)).free) / _MB
            return float(shutil.disk_usage(os.fspath(self._disk_path)).free) / _MB
        except (OSError, ValueError):
            return None
