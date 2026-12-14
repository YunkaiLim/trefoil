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


# -- v1.1: free amounts, nvidia-smi, averaged CPU, probe choice --------------

import subprocess  # noqa: E402
import threading  # noqa: E402

import pytest  # noqa: E402

from trefoil import doctor  # noqa: E402
from trefoil.hardware import CpuAverager, NoGpuProbe, NvidiaSmiProbe, gpu_probe_for  # noqa: E402
from trefoil.hardware.nvsmi import parse_query_output  # noqa: E402

from conftest import make_config  # noqa: E402

SMI_ARGV = [
    "nvidia-smi",
    "--query-gpu=index,name,memory.used,memory.total,temperature.gpu,power.draw,utilization.gpu",
    "--format=csv,noheader,nounits",
]


class FakeRun:
    """Stands in for ``subprocess.run``; nothing is executed."""

    def __init__(self, stdout="", returncode=0, stderr="", error=None):
        self.result = SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)
        self.error = error
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.error is not None:
            raise self.error
        return self.result


def test_free_amounts_are_derived_and_never_negative():
    gpu = GpuReading(0, "GPU", 6000.0, 16000.0)
    assert gpu.vram_free_mb == 10000.0 and gpu.utilization_percent is None
    assert GpuReading(0, "GPU", 9.0, 0.0).vram_free_mb == 0.0
    reading = HardwareReading(5.0, 28800.0, 32000.0)
    assert reading.ram_free_mb == 3200.0
    assert (reading.disk_free_mb, reading.cpu_avg_percent) == (None, None)
    assert HardwareReading(5.0, 3.0, 2.0).ram_free_mb == 0.0


def test_nvml_probe_reads_utilization_when_supported():
    nvml = FakeNvml([{"name": "Card", "used": GIB, "total": 8 * GIB, "temp": 50, "power_mw": 1000}])
    nvml.nvmlDeviceGetUtilizationRates = lambda handle: SimpleNamespace(gpu=37, memory=12)
    assert NvmlProbe(nvml).read()[0][0].utilization_percent == 37.0


def test_nvidia_smi_probe_parses_csv_and_tolerates_missing_readings():
    run = FakeRun("0, NVIDIA Test Card 16GB, 2153, 16303, 41, 35.20, 7\n1, Card, With Comma, 100, 8192, [N/A], [N/A], [Not Supported]\n")
    gpus, note = NvidiaSmiProbe(run=run).read()
    assert note == ""
    assert gpus == (
        GpuReading(0, "NVIDIA Test Card 16GB", 2153.0, 16303.0, temperature_c=41.0, power_w=35.2, utilization_percent=7.0),
        GpuReading(1, "Card, With Comma", 100.0, 8192.0),
    )
    argv, kwargs = run.calls[0]
    assert argv == SMI_ARGV
    assert kwargs["timeout"] == 10.0 and kwargs["capture_output"] and kwargs["check"] is False
    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_nvidia_smi_probe_uses_the_configured_executable():
    run = FakeRun("0, Card, 1, 2, 3, 4, 5\n")
    NvidiaSmiProbe(run=run, exe="custom-nvidia-smi", timeout_s=3).read()
    assert run.calls[0][0][0] == "custom-nvidia-smi" and run.calls[0][1]["timeout"] == 3


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        (FakeRun(error=FileNotFoundError("nvidia-smi")), "nvidia-smi not found"),
        (FakeRun(error=subprocess.TimeoutExpired("nvidia-smi", 10)), "did not answer within 10 s"),
        (FakeRun(error=PermissionError("denied")), "could not run: denied"),
        (FakeRun(returncode=9, stderr="\nNVIDIA-SMI has failed because it couldn't communicate\n"), "exit code 9: NVIDIA-SMI has failed"),
        (FakeRun(""), "nvidia-smi reports no GPUs"),
        (FakeRun("No devices were found\n"), "line 1 has 1 of 7 fields"),
    ],
)
def test_nvidia_smi_probe_turns_every_failure_into_a_note(run, expected):
    gpus, note = NvidiaSmiProbe(run=run).read()
    assert gpus == () and expected in note


def test_nvidia_smi_lines_without_memory_are_left_out_and_named():
    gpus, note = parse_query_output("0, A, 10, 100, 1, 1, 1\nx, B, 10, 100, 1, 1, 1\n2, C, [N/A], 100, 1, 1, 1\n")
    assert [gpu.name for gpu in gpus] == ["A"]
    assert note == "line 2 has no usable index or memory reading; line 3 has no usable index or memory reading"


class FakeCpu:
    """A scripted ``psutil.cpu_percent`` and a hand-moved monotonic clock."""

    def __init__(self, values):
        self.values = list(values)
        self.intervals = []
        self.now = 100.0

    def sample(self, interval):
        self.intervals.append(interval)
        return self.values.pop(0)

    def clock(self):
        return self.now


def test_cpu_averager_warms_up_then_keeps_a_window_of_samples():
    cpu = FakeCpu([50.0, 70.0, 90.0, 10.0])
    averager = CpuAverager(3, interval=0.5, sample_cpu=cpu.sample, clock=cpu.clock)
    assert (averager.latest, averager.average) == (None, None)
    assert averager.sample() == 50.0  # first sample blocks: psutil has no earlier call to compare with
    for _ in range(3):
        cpu.now += 2
        averager.sample()
    assert cpu.intervals == [0.5, None, None, None]
    assert averager.samples == (70.0, 90.0, 10.0)
    assert averager.average == pytest.approx(170.0 / 3) and averager.latest == 10.0


def test_cpu_averager_does_not_resample_too_soon():
    cpu = FakeCpu([40.0, 60.0])
    averager = CpuAverager(2, interval=1.0, sample_cpu=cpu.sample, clock=cpu.clock)
    averager.sample()
    cpu.now += 0.2
    assert averager.sample() == 40.0 and len(cpu.intervals) == 1
    cpu.now += 1.0
    assert averager.sample() == 60.0 and averager.average == 50.0


def test_cpu_averager_without_interval_discards_the_warm_up_reading():
    cpu = FakeCpu([0.0, 30.0])
    averager = CpuAverager(3, interval=0, sample_cpu=cpu.sample, clock=cpu.clock)
    assert averager.sample() == 0.0 and averager.average is None
    assert averager.sample() == 30.0 and averager.samples == (30.0,)
    assert cpu.intervals == [None, None]


def test_cpu_averager_warms_up_once_per_thread():
    cpu = FakeCpu([10.0, 20.0])
    averager = CpuAverager(3, interval=0.1, sample_cpu=cpu.sample, clock=cpu.clock)
    averager.sample()
    cpu.now += 1
    thread = threading.Thread(target=averager.sample)
    thread.start()
    thread.join()
    assert cpu.intervals == [0.1, 0.1]  # psutil keeps its last call per thread


@pytest.mark.parametrize("window", [0, -1, 1.5, True])
def test_cpu_averager_rejects_a_bad_window(window):
    with pytest.raises(ValueError, match="window"):
        CpuAverager(window)


def test_gpu_probe_is_chosen_by_name():
    assert isinstance(gpu_probe_for("nvml"), NvmlProbe)
    assert isinstance(gpu_probe_for("nvidia-smi"), NvidiaSmiProbe)
    assert NoGpuProbe().read() == ((), 'GPU readings switched off ([hardware] gpu_probe = "none")')
    with pytest.raises(ValueError, match="unknown GPU probe 'amd'"):
        gpu_probe_for("amd")


def test_system_backend_from_config_uses_probe_cpu_window_and_disk_path(root):
    config = make_config(root, hardware={"gpu_probe": "nvidia-smi", "cpu_samples": 2})
    assert isinstance(SystemBackend.from_config(config).gpu_probe, NvidiaSmiProbe)

    cpu = FakeCpu([20.0, 40.0])
    config = make_config(root, hardware={"gpu_probe": "none", "cpu_samples": 2})
    backend = SystemBackend.from_config(config, cpu=CpuAverager(2, sample_cpu=cpu.sample, clock=cpu.clock))
    first = backend.read()
    cpu.now += 5
    second = backend.read()
    assert first.gpus == () and "switched off" in first.gpu_note
    assert (first.cpu_percent, first.cpu_avg_percent) == (20.0, 20.0)
    assert (second.cpu_percent, second.cpu_avg_percent) == (40.0, 30.0)
    assert second.disk_free_mb is not None and second.disk_free_mb > 0
    assert 0.0 < second.ram_free_mb <= second.ram_total_mb


def test_system_backend_without_a_readable_disk_path_reports_none(root):
    backend = SystemBackend(gpu_probe=NoGpuProbe(), cpu_interval=0.0, disk_path=root / "missing")
    assert backend.read().disk_free_mb is None
    assert SystemBackend(gpu_probe=NoGpuProbe(), cpu_interval=0.0).read().disk_free_mb is None


def test_doctor_shows_free_amounts_average_cpu_disk_and_gpu_load(root):
    reading = HardwareReading(
        12.0, 8192.0, 32768.0, gpus=(GpuReading(0, "Card", 2048.0, 16384.0, 41.0, 55.0, utilization_percent=30.0),),
        disk_free_mb=51200.0, cpu_avg_percent=18.0,
    )
    report = doctor.collect(make_config(root), FakeBackend(reading), {})
    text = doctor.render(report)
    assert "CPU: 12% (average 18%)" in text
    assert "RAM: 8.0 / 32.0 GB (25%), 24.0 GB free" in text
    assert "Disk: 50.0 GB free" in text
    assert "41 C  55 W  30% busy" in text
    data = report.to_dict()["hardware"]
    assert (data["ram_free_mb"], data["disk_free_mb"], data["cpu_avg_percent"]) == (24576.0, 51200.0, 18.0)
    assert data["gpus"][0]["vram_free_mb"] == 14336.0 and data["gpus"][0]["utilization_percent"] == 30.0


from pathlib import Path  # noqa: E402

from trefoil.config import config_from_dict  # noqa: E402
from trefoil.hardware import select as probe_select  # noqa: E402
from trefoil.hardware.procfs import ProcStatCpu, parse_meminfo  # noqa: E402
from trefoil.hardware.rocmsmi import parse_json_output  # noqa: E402

HARDWARE_FIXTURES = Path(__file__).parent / "fixtures" / "hardware"


def fixture(name: str) -> str:
    return (HARDWARE_FIXTURES / name).read_text(encoding="utf-8")


def which_from(found):
    return lambda name: found.get(name)


def _no_psutil():
    raise ImportError("No module named 'psutil'")


# -- doctor: probe choice and the /proc fallback (issue gov 9) -------------------------------------------------------------------------------


def test_doctor_shows_the_probe_and_why(tmp_path, monkeypatch):
    monkeypatch.setattr(probe_select.shutil, "which", which_from({"nvidia-smi": "/usr/bin/nvidia-smi"}))
    monkeypatch.setattr(probe_select.platform, "system", lambda: "Linux")
    config = config_from_dict({"hardware": {"gpu_probe": "auto"}}, tmp_path)
    report = doctor.collect(config, FakeBackend(), {})
    text = doctor.render(report)
    assert "  GPU probe: nvidia-smi (auto: nvidia-smi found at /usr/bin/nvidia-smi)" in text
    data = report.to_dict()["hardware"]
    assert (data["gpu_probe"], data["gpu_probe_reason"]) == ("nvidia-smi", "auto: nvidia-smi found at /usr/bin/nvidia-smi")


def test_doctor_names_the_proc_fallback(tmp_path):
    config = config_from_dict({"hardware": {"gpu_probe": "none"}}, tmp_path)
    texts = iter([fixture("proc-stat-1"), fixture("proc-stat-2")])
    backend = SystemBackend(
        gpu_probe=NoGpuProbe(), psutil_loader=_no_psutil, system="Linux",
        meminfo=lambda: parse_meminfo(fixture("meminfo")),
        proc_cpu=ProcStatCpu(read_text=lambda: next(texts), sleep=lambda _: None),
    )
    text = doctor.render(doctor.collect(config, backend, {}))
    assert "  GPU probe: none (set in the configuration ([hardware] gpu_probe = \"none\"))" in text
    assert "  RAM read from /proc/meminfo (psutil not importable: No module named 'psutil')" in text
    assert "  CPU read from /proc/stat (psutil not importable" in text
    assert "RAM: 23.4 / 62.5 GB" in text


def test_doctor_shows_amd_cards_from_the_rocm_fixture(tmp_path):
    gpus, _ = parse_json_output(fixture("rocm-smi-multi.json"))
    reading = HardwareReading(5.0, 4000.0, 32000.0, gpus=gpus)
    text = doctor.render(doctor.collect(config_from_dict({}, tmp_path), FakeBackend(reading), {}))
    assert "GPU 0: Instinct Test Accelerator  VRAM 96.0 / 192.0 GB (50%)  58 C  210 W  87% busy" in text
    assert "GPU 10: AMD GPU 10  VRAM 0.0 / 8.0 GB (0%)  temperature n/a  power n/a" in text
