"""Hardware backends beyond Windows + NVIDIA: the rocm-smi probe, the Linux /proc fallback,
macOS, and how ``[hardware] gpu_probe`` picks a probe. Every tool output comes from
``tests/fixtures/hardware``; nothing is executed and no real GPU is needed.

This file deliberately imports nothing from ``conftest`` and nothing that needs psutil.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from trefoil.config import config_from_dict
from trefoil.hardware import (
    GPU_PROBES,
    GpuReading,
    NoGpuProbe,
    NvidiaSmiProbe,
    NvmlProbe,
    RocmSmiProbe,
    SystemBackend,
    choose_gpu_probe,
    gpu_probe_for,
)
from trefoil.hardware import select as probe_select
from trefoil.hardware.nvsmi import parse_query_output
from trefoil.hardware.procfs import ProcStatCpu, parse_meminfo, parse_proc_stat
from trefoil.hardware.rocmsmi import parse_json_output

FIXTURES = Path(__file__).parent / "fixtures" / "hardware"
MB = 1024 * 1024


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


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


def which_from(found: dict[str, str]):
    return lambda name: found.get(name)


# -- nvidia-smi, from fixture files ----------------------------------------------------


def test_nvidia_smi_single_card_fixture():
    gpus, note = parse_query_output(fixture("nvidia-smi-single.csv"))
    assert note == ""
    assert gpus == (GpuReading(0, "NVIDIA Test Card 16GB", 2153.0, 16303.0, 41.0, 35.2, 7.0),)


def test_nvidia_smi_multi_gpu_fixture_keeps_names_and_unknown_readings():
    gpus, note = parse_query_output(fixture("nvidia-smi-multi.csv"))
    assert [gpu.index for gpu in gpus] == [0, 1, 3]
    assert gpus[0] == GpuReading(0, "NVIDIA Test Card 24GB", 20480.0, 24564.0, 71.0, 312.45, 98.0)
    assert gpus[1] == GpuReading(1, "NVIDIA Test Card, Laptop", 512.0, 8188.0)  # [N/A] and [Not Supported] are None
    assert gpus[2].name == "GPU 3" and gpus[2].power_w is None and gpus[2].temperature_c == 30.0
    assert note == "line 3 has no usable index or memory reading"


def test_nvidia_smi_no_devices_fixture_is_a_note():
    gpus, note = NvidiaSmiProbe(run=FakeRun(fixture("nvidia-smi-no-devices.txt"))).read()
    assert gpus == () and note.startswith("nvidia-smi reports no GPUs")


# -- rocm-smi --------------------------------------------------------------------------


def test_rocm_smi_probe_runs_one_json_query_without_a_window():
    run = FakeRun(fixture("rocm-smi-single.json"))
    gpus, note = RocmSmiProbe(run=run).read()
    argv, kwargs = run.calls[0]
    assert argv == ["rocm-smi", "--showproductname", "--showmeminfo", "vram", "--showtemp", "--showpower", "--showuse", "--json"]
    assert kwargs["timeout"] == 10.0 and kwargs["capture_output"] and kwargs["check"] is False
    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
    assert note == ""
    assert gpus == (
        GpuReading(
            0, "Radeon Test Card 24GB", 1209008128 / MB, 25753026560 / MB,
            temperature_c=41.0, power_w=15.0, utilization_percent=3.0,
        ),
    )


def test_rocm_smi_multi_gpu_fixture():
    gpus, note = parse_json_output(fixture("rocm-smi-multi.json"))
    # numeric order, not text order; the "system" entry is not a card
    assert [gpu.index for gpu in gpus] == [0, 2, 10]
    accelerator, small, blank = gpus
    # no edge sensor: the junction temperature stands in; the "Max" power is a cap and is ignored
    assert accelerator == GpuReading(
        0, "Instinct Test Accelerator", 103070826496 / MB, 206141652992 / MB,
        temperature_c=58.0, power_w=210.0, utilization_percent=87.0,
    )
    assert small.name == "Radeon Test Card 16GB" and small.power_w == 9.0 and small.vram_used_mb == 512.0
    # every reading N/A and only a hex model id: a plain name and None readings
    assert blank == GpuReading(10, "AMD GPU 10", 0.0, 8573157376 / MB)
    assert note == "card3 has no usable VRAM reading"


def test_rocm_smi_skips_warning_lines_before_the_json():
    gpus, note = RocmSmiProbe(run=FakeRun(fixture("rocm-smi-warning-preamble.txt"))).read()
    assert note == "" and len(gpus) == 1
    assert (gpus[0].name, gpus[0].vram_used_mb, gpus[0].temperature_c) == ("Radeon Test Card 8GB", 2048.0, 47.0)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (fixture("rocm-smi-no-gpu.txt"), "rocm-smi reports no GPUs (no JSON in its output: ERROR: no AMD GPU found"),
        ("", "rocm-smi reports no GPUs (empty output)"),
        ("{}", "rocm-smi reports no GPUs"),
        ('{"card0": {"GPU use (%)": "3"', "no JSON in its output"),
        ("{card0}", "unreadable JSON"),
        ('{"card0": "N/A"}', "card0 has no readings"),
        ('{"system": {"Driver version": "1"}}', "rocm-smi reports no GPUs"),
    ],
)
def test_rocm_smi_output_without_cards_is_a_note(text, expected):
    gpus, note = parse_json_output(text)
    assert gpus == () and expected in note


def test_rocm_smi_reads_numbers_given_as_json_numbers_and_percent_signs():
    gpus, _ = parse_json_output(
        '{"card1": {"VRAM Total Memory (B)": 2097152, "VRAM Total Used Memory (B)": 1048576, '
        '"GPU use (%)": "45%", "Temperature (Sensor edge) (C)": "NaN", "Card SKU": "Test SKU"}}'
    )
    assert gpus == (GpuReading(1, "Test SKU", 1.0, 2.0, utilization_percent=45.0),)


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        (FakeRun(error=FileNotFoundError("rocm-smi")), "rocm-smi not found (is ROCm installed?)"),
        (FakeRun(error=subprocess.TimeoutExpired("rocm-smi", 10)), "rocm-smi did not answer within 10 s"),
        (FakeRun(error=PermissionError("denied")), "rocm-smi could not run: denied"),
        (FakeRun(returncode=2, stderr="\nERROR: GPU[0] : unable to read\n"), "exit code 2: ERROR: GPU[0] : unable to read"),
    ],
)
def test_rocm_smi_probe_turns_every_failure_into_a_note(run, expected):
    gpus, note = RocmSmiProbe(run=run).read()
    assert gpus == () and expected in note


def test_rocm_smi_probe_uses_the_given_executable_and_timeout():
    run = FakeRun(fixture("rocm-smi-single.json"))
    RocmSmiProbe(run=run, exe="/opt/rocm/bin/rocm-smi", timeout_s=3).read()
    assert run.calls[0][0][0] == "/opt/rocm/bin/rocm-smi" and run.calls[0][1]["timeout"] == 3


# -- Linux /proc fallback -----------------------------------------------------------------


def test_meminfo_uses_mem_available():
    assert parse_meminfo(fixture("meminfo")) == (64000.0, 40000.0)


def test_meminfo_without_mem_available_adds_free_buffers_and_cache():
    assert parse_meminfo(fixture("meminfo-old-kernel")) == (8000.0, 3250.0)


def test_meminfo_without_a_total_is_an_error():
    with pytest.raises(ValueError, match="MemTotal"):
        parse_meminfo("MemFree: 10 kB\nnonsense\nBroken: x kB\n")


def test_meminfo_never_reports_more_available_than_total():
    assert parse_meminfo("MemTotal: 1024 kB\nMemAvailable: 4096 kB\n") == (1.0, 1.0)


def test_proc_stat_counts_iowait_as_idle_and_leaves_guest_time_out():
    busy, total = parse_proc_stat(fixture("proc-stat-1"))
    assert (busy, total) == (13850.0, 94850.0)
    with pytest.raises(ValueError):
        parse_proc_stat("cpu0 1 2 3 4\n")


def test_proc_stat_cpu_measures_between_two_readings():
    texts = iter([fixture("proc-stat-1"), fixture("proc-stat-2")])
    sleeps = []
    cpu = ProcStatCpu(read_text=lambda: next(texts), sleep=sleeps.append)
    assert cpu(0.5) == pytest.approx(100.0 * 800 / 1700)
    assert sleeps == [0.5]


def test_proc_stat_cpu_without_an_interval_compares_with_the_previous_call():
    texts = iter([fixture("proc-stat-1"), fixture("proc-stat-2"), fixture("proc-stat-2")])
    cpu = ProcStatCpu(read_text=lambda: next(texts), sleep=lambda _: None)
    assert cpu(None) == 0.0  # warm-up, like psutil
    assert cpu(None) == pytest.approx(100.0 * 800 / 1700)
    assert cpu(None) == 0.0  # nothing happened in between


def _no_psutil():
    raise ImportError("No module named 'psutil'")


def test_system_backend_on_linux_falls_back_to_proc_without_psutil(tmp_path):
    texts = iter([fixture("proc-stat-1"), fixture("proc-stat-2")])
    backend = SystemBackend(
        gpu_probe=NoGpuProbe(),
        cpu_interval=0.2,
        disk_path=tmp_path,
        psutil_loader=_no_psutil,
        system="Linux",
        meminfo=lambda: parse_meminfo(fixture("meminfo")),
        proc_cpu=ProcStatCpu(read_text=lambda: next(texts), sleep=lambda _: None),
    )
    reading = backend.read()
    assert (reading.ram_total_mb, reading.ram_used_mb, reading.ram_free_mb) == (64000.0, 24000.0, 40000.0)
    assert reading.cpu_percent == pytest.approx(100.0 * 800 / 1700)
    assert reading.disk_free_mb is not None and reading.disk_free_mb > 0  # shutil.disk_usage
    assert backend.memory_source == "/proc/meminfo (psutil not importable: No module named 'psutil')"
    assert backend.cpu_source.startswith("/proc/stat (psutil not importable")


def test_system_backend_falls_back_when_psutil_cannot_read_memory():
    class BrokenPsutil:
        def virtual_memory(self):
            raise OSError("no access to /sys")

        def cpu_percent(self, interval):
            return 12.0

    backend = SystemBackend(
        gpu_probe=NoGpuProbe(), cpu_interval=0.0, psutil_loader=BrokenPsutil, system="Linux",
        meminfo=lambda: parse_meminfo(fixture("meminfo-old-kernel")),
    )
    reading = backend.read()
    assert reading.ram_total_mb == 8000.0 and backend.memory_source.startswith("/proc/meminfo (psutil could not read memory")
    assert backend.cpu_source == "psutil"


def test_system_backend_uses_psutil_when_it_is_there():
    fake = SimpleNamespace(
        virtual_memory=lambda: SimpleNamespace(total=32 * 1024 * MB, available=8 * 1024 * MB),
        cpu_percent=lambda interval: 25.0,
    )
    backend = SystemBackend(gpu_probe=NoGpuProbe(), cpu_interval=0.0, psutil_loader=lambda: fake, system="Linux",
                            meminfo=lambda: pytest.fail("/proc/meminfo must not be read"))
    reading = backend.read()
    assert (reading.ram_used_mb, reading.ram_total_mb) == (24 * 1024.0, 32 * 1024.0)
    assert backend.memory_source == "psutil"


@pytest.mark.parametrize("system", ["Darwin", "Windows"])
def test_without_psutil_there_is_no_fallback_off_linux(system):
    backend = SystemBackend(gpu_probe=NoGpuProbe(), cpu_interval=0.0, psutil_loader=_no_psutil, system=system)
    with pytest.raises(RuntimeError, match=f"no RAM fallback on {system}"):
        backend.read()


# -- probe choice -------------------------------------------------------------------------


def test_probe_names():
    assert GPU_PROBES == ("nvml", "nvidia-smi", "rocm-smi", "none", "auto")
    assert isinstance(gpu_probe_for("rocm-smi"), RocmSmiProbe)
    assert isinstance(gpu_probe_for("nvidia-smi"), NvidiaSmiProbe)
    assert isinstance(gpu_probe_for("nvml"), NvmlProbe)
    with pytest.raises(ValueError, match="unknown GPU probe 'auto'"):
        gpu_probe_for("auto")  # resolved when the configuration loads, never here


@pytest.mark.parametrize(
    ("system", "found", "probe", "reason"),
    [
        ("Linux", {"nvidia-smi": "/usr/bin/nvidia-smi"}, "nvidia-smi", "auto: nvidia-smi found at /usr/bin/nvidia-smi"),
        ("Windows", {"nvidia-smi": "C:\\Windows\\System32\\nvidia-smi.exe"}, "nvidia-smi", "found at C:\\Windows"),
        ("Linux", {"rocm-smi": "/opt/rocm/bin/rocm-smi"}, "rocm-smi", "auto: rocm-smi found at /opt/rocm/bin/rocm-smi"),
        ("Linux", {"nvidia-smi": "/usr/bin/nvidia-smi", "rocm-smi": "/opt/rocm/bin/rocm-smi"}, "nvidia-smi",
         'rocm-smi is on PATH too, set gpu_probe = "rocm-smi"'),
        ("Linux", {}, "nvml", "neither nvidia-smi nor rocm-smi is on PATH"),
        ("Windows", {}, "nvml", 'set gpu_probe = "none" on a machine without a GPU'),
        ("Darwin", {"nvidia-smi": "/usr/local/bin/nvidia-smi"}, "none", "auto on macOS: no GPU probe on macOS"),
    ],
)
def test_auto_picks_a_probe_and_says_why(system, found, probe, reason):
    choice = choose_gpu_probe("auto", system=system, which=which_from(found))
    assert (choice.name, choice.setting) == (probe, "auto")
    assert reason in choice.reason


def test_a_named_probe_is_kept_and_the_default_says_it_is_the_default():
    assert choose_gpu_probe("rocm-smi", system="Linux", which=which_from({})).reason == (
        'set in the configuration ([hardware] gpu_probe = "rocm-smi")'
    )
    default = choose_gpu_probe(None, system="Linux", which=which_from({}))
    assert (default.name, default.setting, default.reason) == ("nvml", "", "the default; [hardware] gpu_probe is not set")
    on_mac = choose_gpu_probe(None, system="Darwin", which=which_from({}))
    assert on_mac.name == "nvml" and 'on macOS set gpu_probe = "none" or "auto"' in on_mac.reason
    assert "macOS" not in choose_gpu_probe("none", system="Darwin", which=which_from({})).reason
    with pytest.raises(ValueError, match="unknown GPU probe 'amd'"):
        choose_gpu_probe("amd")


def test_none_on_macos_carries_a_clear_note():
    gpus, note = gpu_probe_for("none", system="Darwin").read()
    assert gpus == ()
    assert note.startswith("no GPU probe on macOS: nvidia-smi and rocm-smi do not run there")
    assert "RAM and CPU limits still apply" in note
    assert gpu_probe_for("none", system="Linux").read()[1] == 'GPU readings switched off ([hardware] gpu_probe = "none")'


def test_the_configuration_resolves_auto_once(tmp_path, monkeypatch):
    monkeypatch.setattr(probe_select.shutil, "which", which_from({"rocm-smi": "/opt/rocm/bin/rocm-smi"}))
    monkeypatch.setattr(probe_select.platform, "system", lambda: "Linux")
    config = config_from_dict({"hardware": {"gpu_probe": "auto"}}, tmp_path)
    assert (config.hardware.gpu_probe, config.hardware.gpu_probe_setting) == ("rocm-smi", "auto")
    assert config.hardware.gpu_probe_reason == "auto: rocm-smi found at /opt/rocm/bin/rocm-smi"
    assert isinstance(SystemBackend.from_config(config, psutil_loader=_no_psutil, system="Linux").gpu_probe, RocmSmiProbe)


def test_auto_on_macos_turns_gpu_checks_off_like_none(tmp_path, monkeypatch):
    monkeypatch.setattr(probe_select.platform, "system", lambda: "Darwin")
    config = config_from_dict({"hardware": {"gpu_probe": "auto"}}, tmp_path)
    # the scheduler and the governor only know "none" as "GPU checks off"; auto on macOS becomes exactly that
    assert config.hardware.gpu_probe == "none"
    backend = SystemBackend.from_config(config, system="Darwin")
    assert "no GPU probe on macOS" in backend.gpu_probe.read()[1]


def test_a_bad_probe_name_is_a_configuration_problem(tmp_path):
    from trefoil.config import ConfigError

    with pytest.raises(ConfigError, match="gpu_probe must be one of nvml, nvidia-smi, rocm-smi, none, auto"):
        config_from_dict({"hardware": {"gpu_probe": "amd"}}, tmp_path)
