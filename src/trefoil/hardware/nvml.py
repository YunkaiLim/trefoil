"""NVIDIA readings through NVML (the ``nvidia-ml-py`` package, imported as ``pynvml``)."""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import Any

from trefoil.hardware.base import GpuReading

_MB = 1024 * 1024


class NvmlProbe:
    """Returns ``(gpus, note)``. Any failure yields no GPUs and a note saying why."""

    def __init__(self, module: ModuleType | Any | None = None):
        self._module = module

    def read(self) -> tuple[tuple[GpuReading, ...], str]:
        nvml = self._module
        if nvml is None:
            try:
                nvml = importlib.import_module("pynvml")
            except Exception as exc:  # the package is optional at run time
                return (), f"NVML library not importable: {exc}"
        try:
            nvml.nvmlInit()
        except Exception as exc:
            return (), f"NVML not available (no NVIDIA driver or GPU?): {exc}"
        try:
            gpus = []
            for index in range(int(nvml.nvmlDeviceGetCount())):
                handle = nvml.nvmlDeviceGetHandleByIndex(index)
                memory = _optional(lambda: nvml.nvmlDeviceGetMemoryInfo(handle, version=nvml.nvmlMemory_v2))
                if memory is None:  # older drivers and bindings
                    memory = nvml.nvmlDeviceGetMemoryInfo(handle)
                gpus.append(
                    GpuReading(
                        index=index,
                        name=_text(_optional(lambda: nvml.nvmlDeviceGetName(handle))) or f"GPU {index}",
                        vram_used_mb=float(memory.used) / _MB,
                        vram_total_mb=float(memory.total) / _MB,
                        temperature_c=_number(
                            _optional(lambda: nvml.nvmlDeviceGetTemperature(handle, nvml.NVML_TEMPERATURE_GPU))
                        ),
                        power_w=_number(_optional(lambda: nvml.nvmlDeviceGetPowerUsage(handle)), scale=0.001),
                        utilization_percent=_number(
                            _optional(lambda: nvml.nvmlDeviceGetUtilizationRates(handle).gpu)
                        ),
                    )
                )
        except Exception as exc:
            return (), f"NVML query failed: {exc}"
        finally:
            try:
                nvml.nvmlShutdown()
            except Exception:
                pass
        if not gpus:
            return (), "NVML reports no GPUs"
        return tuple(gpus), ""


def _optional(call):
    """Some readings are unsupported on some cards; treat that as 'unknown'."""
    try:
        return call()
    except Exception:
        return None


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value) if value is not None else ""


def _number(value: Any, scale: float = 1.0) -> float | None:
    return None if value is None else float(value) * scale
