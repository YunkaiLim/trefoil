from datetime import datetime, timezone

import pytest

from trefoil.config import ConfigError, Thresholds
from trefoil.hardware import GpuReading, HardwareReading
from trefoil.hardware.fake import IDLE, NO_GPU
from trefoil.locks import LockState
from trefoil.resources import (
    DEFAULT_SLOTS,
    Demands,
    ResourceSettings,
    check,
    demands_of,
    fits,
    load_resource_settings,
    parse_resources,
    resource_settings_from_table,
)

from conftest import make_config

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
OFF = Thresholds(gpu_vram_percent=0, gpu_temperature_c=0, cpu_percent=0, ram_percent=0)  # only what a test sets


def ask(demands, running=(), hardware=IDLE, warming=(), locks=None, thresholds=OFF, **kwargs):
    return fits(demands, list(running), hardware, list(warming), locks or {}, thresholds, **kwargs)


# -- parsing -----------------------------------------------------------------------


def test_resource_strings_become_demands():
    demands = demands_of(["slot:engine", "lock:engine", {"lock": "gpu"}, "ram_mb: 4000", "vram_mb:6000"])
    assert demands == Demands(frozenset({"engine"}), frozenset({"engine", "gpu"}), 4000.0, 6000.0)
    assert demands.wants_gpu and demands.entries == ("slot:engine", "lock:engine", "lock:gpu", "ram_mb:4000", "vram_mb:6000")
    assert demands_of(["slot:gpu-heavy"]).wants_gpu and not demands_of(["slot:browser", "ram_mb:100"]).wants_gpu


def test_bad_resource_strings_are_all_named():
    demands, problems = parse_resources(["slot:engine", "disk:5", "ram_mb:-1", "ram_mb:10", "ram_mb:20", "lock:"])
    assert demands == Demands(frozenset({"engine"}), frozenset(), 10.0, 0.0)
    assert [problem.split(":")[0] for problem in problems] == ["resource 2", "resource 3", "resource 5", "resource 6"]
    assert "ram_mb is given more than once" in problems[2]
    with pytest.raises(ValueError, match="resource 2"):
        demands_of(["slot:a", "nope"])


def test_resource_settings_default_and_override(root):
    assert load_resource_settings(make_config(root)) == ResourceSettings()
    assert ResourceSettings().slots == DEFAULT_SLOTS and ResourceSettings().capacity("unknown") == 1
    settings = resource_settings_from_table(
        {"slots": {"engine": 2, "phone": 0}, "ram_reserve_mb": 2048, "vram_reserve_mb": 512, "default_capacity": 3,
         "locks": {"engine": {"path": "x", "format": "pid|owner|iso"}}}
    )
    assert settings.capacity("engine") == 2 and settings.capacity("phone") == 0 and settings.capacity("browser") == 1
    assert settings.capacity("scanner") == 3
    assert (settings.ram_reserve_mb, settings.vram_reserve_mb) == (2048.0, 512.0)


def test_resource_table_lists_every_problem():
    with pytest.raises(ConfigError) as caught:
        resource_settings_from_table({"slots": {"engine": -1, "bad name": 1}, "ram_reserve_mb": "lots", "colour": 1})
    assert caught.value.problems == [
        "[resources] unknown key 'colour'",
        "[resources.slots] engine must be a whole number of 0 or more",
        "[resources.slots] 'bad name' is not a usable slot name",
        "[resources] ram_reserve_mb must be a number of 0 or more",
    ]


# -- slots and locks ------------------------------------------------------------------


def test_disjoint_resource_sets_run_together():
    engine = demands_of(["slot:engine", "lock:engine"])
    browser = demands_of(["slot:browser"])
    text = Demands()
    assert ask(engine, running=[browser, text, text]) == (True, ())
    assert ask(browser, running=[engine, text]) == (True, ())
    assert ask(text, running=[engine, browser, text, text]) == (True, ())


def test_a_full_slot_holds_and_capacity_comes_from_settings():
    engine = demands_of(["slot:engine"])
    assert ask(engine, running=[engine]) == (False, ("slot engine is full (1 of 1 in use)",))
    roomy = ResourceSettings(slots={"engine": 2})
    assert ask(engine, running=[engine], settings=roomy) == (True, ())
    assert ask(demands_of(["slot:phone"]), settings=ResourceSettings(slots={"phone": 0})) == (False, ("slot phone has capacity 0",))


def test_locks_hold_when_claimed_by_a_running_task_or_held_by_anyone_else():
    needs = demands_of(["lock:engine"])
    held = LockState(True, "outside-tool 99", 99, NOW, "")
    assert ask(needs, running=[needs]) == (False, ("lock engine is claimed by a running task",))
    assert ask(needs, locks={"engine": held}) == (
        False, ("lock engine is held by 'outside-tool 99' since 2026-01-05 12:00 UTC",)
    )
    assert ask(needs, locks={"engine": LockState(False)}) == (True, ())
    stale = LockState(True, "gone 7", 7, NOW, "looks stale: pid 7 is not running")
    assert ask(needs, locks={"engine": stale})[0] is False  # stale-looking locks still hold; Trefoil never removes them


def test_a_lock_held_by_the_task_itself_does_not_hold_it():
    needs = demands_of(["lock:engine"])
    mine = LockState(True, "nightly-build 4321 tag", 4321, NOW, "")
    assert ask(needs, locks={"engine": mine}, members=["nightly-build"]) == (True, ())
    assert ask(needs, locks={"engine": mine}, members=["nightly"])[0] is False  # whole tokens only


def test_a_lock_without_a_lock_file_only_counts_declared_use():
    result = check(demands_of(["lock:phone"]), [], IDLE, [], {}, OFF)
    assert result.ok and result.notes == ("lock phone has no lock file configured; only declared use is counted",)


# -- hardware ---------------------------------------------------------------------------


def reading(ram_used=4000.0, vram_used=1000.0, cpu=5.0, cpu_avg=None, gpus=None):
    if gpus is None:
        gpus = (GpuReading(0, "GPU", vram_used, 16000.0, temperature_c=40.0),)
    return HardwareReading(cpu, ram_used, 32000.0, gpus=gpus, cpu_avg_percent=cpu_avg)


def test_free_ram_minimum_holds_every_task_and_counts_its_amount():
    limits = Thresholds(**{**OFF.__dict__, "ram_free_mb_min": 8000})
    assert ask(Demands(), hardware=reading(ram_used=26000), thresholds=limits) == (
        False, ("free RAM 6000 MB is below the 8000 MB minimum",)
    )
    assert ask(demands_of(["ram_mb:6000"]), hardware=reading(ram_used=20000), thresholds=limits) == (
        False, ("starting it would leave 6000 MB of free RAM (minimum 8000 MB)",)
    )
    assert ask(demands_of(["ram_mb:4000"]), hardware=reading(ram_used=20000), thresholds=limits) == (True, ())


def test_ram_reserve_and_plain_shortage():
    assert ask(demands_of(["ram_mb:4000"]), hardware=reading(ram_used=26000), settings=ResourceSettings(ram_reserve_mb=3000)) == (
        False, ("starting it would leave 2000 MB of free RAM (minimum 3000 MB)",)
    )
    assert ask(demands_of(["ram_mb:9000"]), hardware=reading(ram_used=26000)) == (
        False, ("it needs 9000 MB of RAM but 6000 MB is free",)
    )


def test_warming_tasks_add_their_amounts():
    limits = Thresholds(**{**OFF.__dict__, "ram_free_mb_min": 8000})
    warming = [demands_of(["ram_mb:8000"])]
    assert ask(demands_of(["ram_mb:2000"]), hardware=reading(ram_used=12000), warming=warming, thresholds=limits) == (True, ())
    ok, reasons = ask(demands_of(["ram_mb:2000"]), hardware=reading(ram_used=16000), warming=warming, thresholds=limits)
    assert not ok and reasons == ("starting it would leave 6000 MB of free RAM (minimum 8000 MB) (including 1 warming task)",)
    # even a task that declares nothing is held while warming tasks would use up the margin
    ok, reasons = ask(Demands(), hardware=reading(ram_used=17000), warming=warming, thresholds=limits)
    assert not ok and "would leave 7000 MB" in reasons[0]


def test_used_vram_maximum_only_holds_tasks_that_want_a_gpu():
    limits = Thresholds(**{**OFF.__dict__, "gpu_vram_used_mb_max": 6000})
    busy = reading(vram_used=9000)
    assert ask(Demands(), hardware=busy, thresholds=limits) == (True, ())
    assert ask(demands_of(["slot:browser"]), hardware=busy, thresholds=limits) == (True, ())
    assert ask(demands_of(["vram_mb:2000"]), hardware=busy, thresholds=limits) == (
        False, (
            "GPU 0 VRAM used 9000 MB is over the 6000 MB maximum",
            "starting it would push used VRAM to 11000 MB on the least-loaded GPU (maximum 6000 MB)",
        )
    )
    calm = reading(vram_used=3000)
    assert ask(demands_of(["vram_mb:4000"]), hardware=calm, thresholds=limits) == (
        False, ("starting it would push used VRAM to 7000 MB on the least-loaded GPU (maximum 6000 MB)",)
    )
    assert ask(demands_of(["vram_mb:2000"]), hardware=calm, thresholds=limits) == (True, ())


def test_vram_reserve_uses_the_gpu_with_most_free_memory():
    gpus = (GpuReading(0, "A", 15000.0, 16000.0), GpuReading(1, "B", 4000.0, 16000.0))
    settings = ResourceSettings(vram_reserve_mb=2000)
    assert ask(demands_of(["vram_mb:10000"]), hardware=reading(gpus=gpus), settings=settings) == (True, ())
    assert ask(demands_of(["vram_mb:11000"]), hardware=reading(gpus=gpus), settings=settings) == (
        False, ("starting it would leave 1000 MB of free VRAM on GPU 1 (reserve 2000 MB)",)
    )


def test_averaged_cpu_holds_and_a_single_spike_does_not():
    limits = Thresholds(**{**OFF.__dict__, "cpu_avg_percent_max": 80})
    assert ask(Demands(), hardware=reading(cpu=100, cpu_avg=40), thresholds=limits) == (True, ())
    assert ask(Demands(), hardware=reading(cpu=50, cpu_avg=85), thresholds=limits) == (
        False, ("average CPU 85% is over the 80% maximum",)
    )


def test_missing_readings_are_notes_not_holds():
    gpu_task = demands_of(["vram_mb:4000"])
    limits = Thresholds(disk_free_mb_min=100, cpu_percent=0, ram_percent=0)
    result = check(gpu_task, [], NO_GPU, [], {}, limits, gpu_probe_off=True)  # [hardware] gpu_probe = "none"
    assert result.ok
    assert result.notes == ("disk check skipped: no free-space reading", "GPU checks skipped: fake backend without a GPU")
    blind = check(Demands(), [], None, [], {}, OFF)
    assert blind.ok and blind.notes == ("hardware checks skipped: no reading",)


def test_a_failed_gpu_probe_holds_gpu_work_while_a_vram_limit_applies():
    blind = HardwareReading(5.0, 4000.0, 32000.0, gpus=(), gpu_note="nvidia-smi did not answer within 10 s")
    limits = Thresholds(**{**OFF.__dict__, "gpu_vram_used_mb_max": 6000})
    held = check(demands_of(["slot:gpu-heavy", "vram_mb:6000"]), [], blind, [], {}, limits)
    assert held.reasons == ("no GPU reading (nvidia-smi did not answer within 10 s); the VRAM limits cannot be checked, "
                            "so GPU work waits",)
    assert check(demands_of(["vram_mb:6000"]), [], blind, [], {}, OFF).ok is False  # its own amount cannot be checked
    assert check(demands_of(["slot:gpu-heavy"]), [], blind, [], {}, OFF).ok  # no VRAM limit at all: a note
    assert check(Demands(), [], blind, [], {}, limits).ok  # work that wants no GPU is not held


def test_every_reason_is_listed_together():
    limits = Thresholds(**{**OFF.__dict__, "ram_free_mb_min": 8000, "gpu_vram_used_mb_max": 6000})
    demands = demands_of(["slot:engine", "lock:engine", "vram_mb:1000"])
    ok, reasons = ask(
        demands, running=[demands_of(["slot:engine"])], hardware=reading(ram_used=30000, vram_used=9000),
        locks={"engine": LockState(True, "other", None, None, "")}, thresholds=limits,
    )
    assert not ok and reasons == (
        "slot engine is full (1 of 1 in use)",
        "lock engine is held by 'other'",
        "free RAM 2000 MB is below the 8000 MB minimum",
        "GPU 0 VRAM used 9000 MB is over the 6000 MB maximum",
        "starting it would push used VRAM to 10000 MB on the least-loaded GPU (maximum 6000 MB)",
    )
