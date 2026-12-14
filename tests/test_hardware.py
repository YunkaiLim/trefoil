from types import SimpleNamespace

from trefoil.hardware import FakeBackend, GpuReading, HardwareReading, NvmlProbe, SystemBackend
from trefoil.hardware.fake import IDLE, NO_GPU


class FakeNvml:
    """Mimics the parts of ``pynvml`` Trefoil calls. No driver, no GPU."""

    NVML_TEMPERATURE_GPU = 0

    def __init__(self, gpus, fail_init=False, power_unsupported=False):
        self.gpus = gpus
        self.fail_init = fail_init
        self.power_unsupported = power_unsupported
        self.shutdowns = 0

    def nvmlInit(self):
        if self.fail_init:
            raise RuntimeError("NVML Shared Library Not Found")

    def nvmlShutdown(self):
        self.shutdowns += 1

    def nvmlDeviceGetCount(self):
        return len(self.gpus)

    def nvmlDeviceGetHandleByIndex(self, index):
        return self.gpus[index]

    def nvmlDeviceGetName(self, handle):
        return handle["name"]

    def nvmlDeviceGetMemoryInfo(self, handle):
        return SimpleNamespace(used=handle["used"], total=handle["total"])

    def nvmlDeviceGetTemperature(self, handle, sensor):
        return handle["temp"]

    def nvmlDeviceGetPowerUsage(self, handle):
        if self.power_unsupported:
            raise RuntimeError("Not Supported")
        return handle["power_mw"]


GIB = 1024**3


def test_nvml_probe_reads_vram_temperature_and_power():
    nvml = FakeNvml([{"name": b"NVIDIA GeForce RTX 4090", "used": 6 * GIB, "total": 24 * GIB, "temp": 61, "power_mw": 185_500}])
    gpus, note = NvmlProbe(nvml).read()
    assert note == ""
    assert gpus == (
        GpuReading(index=0, name="NVIDIA GeForce RTX 4090", vram_used_mb=6144.0, vram_total_mb=24576.0, temperature_c=61.0, power_w=185.5),
    )
    assert gpus[0].vram_percent == 25.0
    assert nvml.shutdowns == 1


def test_nvml_probe_tolerates_unsupported_readings():
    nvml = FakeNvml([{"name": "Card", "used": GIB, "total": 8 * GIB, "temp": 50, "power_mw": 0}], power_unsupported=True)
    gpus, _ = NvmlProbe(nvml).read()
    assert gpus[0].power_w is None
    assert gpus[0].temperature_c == 50.0


def test_nvml_probe_without_driver_reports_why():
    gpus, note = NvmlProbe(FakeNvml([], fail_init=True)).read()
    assert gpus == ()
    assert "NVML not available" in note and "Shared Library Not Found" in note


def test_nvml_probe_with_no_devices():
    gpus, note = NvmlProbe(FakeNvml([])).read()
    assert gpus == () and note == "NVML reports no GPUs"


def test_system_backend_reads_cpu_and_ram_without_a_gpu():
    backend = SystemBackend(gpu_probe=NvmlProbe(FakeNvml([], fail_init=True)), cpu_interval=0.0)
    reading = backend.read()
    assert 0.0 <= reading.cpu_percent <= 100.0
    assert 0.0 < reading.ram_used_mb < reading.ram_total_mb
    assert reading.gpus == () and reading.gpu_note


def test_fake_backend_scripts_readings():
    busy = HardwareReading(cpu_percent=99.0, ram_used_mb=1.0, ram_total_mb=2.0)
    backend = FakeBackend([IDLE, busy])
    assert [backend.read(), backend.read(), backend.read()] == [IDLE, busy, busy]
    assert backend.reads == 3
    assert FakeBackend(NO_GPU).read().gpus == ()
    assert FakeBackend(lambda: busy).read() is busy


def test_nvml_prefers_v2():
    module = FakeNvml([{}])
    module.nvmlMemory_v2 = 42
    module.nvmlDeviceGetMemoryInfo = lambda handle, version: SimpleNamespace(used=version * GIB, total=64 * GIB)
    assert NvmlProbe(module).read()[0][0].vram_used_mb == 42 * 1024
