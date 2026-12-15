"""Hardware readings behind a small backend interface."""

from trefoil.hardware.averager import CpuAverager
from trefoil.hardware.base import GpuProbe, GpuReading, HardwareBackend, HardwareReading
from trefoil.hardware.fake import FakeBackend
from trefoil.hardware.nvml import NvmlProbe
from trefoil.hardware.nvsmi import NvidiaSmiProbe
from trefoil.hardware.rocmsmi import RocmSmiProbe
from trefoil.hardware.select import GPU_PROBES, ProbeChoice, choose_gpu_probe
from trefoil.hardware.system import NoGpuProbe, SystemBackend, gpu_probe_for

__all__ = [
    "GPU_PROBES",
    "CpuAverager",
    "FakeBackend",
    "GpuProbe",
    "GpuReading",
    "HardwareBackend",
    "HardwareReading",
    "NoGpuProbe",
    "NvidiaSmiProbe",
    "NvmlProbe",
    "ProbeChoice",
    "RocmSmiProbe",
    "SystemBackend",
    "choose_gpu_probe",
    "gpu_probe_for",
]
