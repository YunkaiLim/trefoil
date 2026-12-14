from datetime import datetime, timedelta, timezone

from trefoil.cards import Quota
from trefoil.config import Lane, QuotaWindow
from trefoil.hardware import GpuReading, HardwareReading
from trefoil.hardware.fake import IDLE, NO_GPU
from trefoil.quota import QuotaState, estimate_minutes, overlap_minutes, window_bounds
from trefoil.scheduler import JobView, Snapshot, decide, over_threshold

from conftest import make_config

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def view(resource_class="light", lane="claude", policy="normal", minutes=15.0):
    return JobView(id="job1", lane=lane, resource_class=resource_class, window_policy=policy, estimate_minutes=minutes)


def snap(running=None, hardware=IDLE, quota=None, normal_waiting=None, warming=None, now=NOW):
    return Snapshot(now=now, running=running or {}, hardware=hardware, quota=quota or {}, normal_waiting=normal_waiting or {}, warming=warming or {})


def window(used, budget=120.0, minutes_left=200.0, backfill=30.0):
    return QuotaState("claude", NOW - timedelta(minutes=300 - minutes_left), NOW + timedelta(minutes=minutes_left), budget, used, backfill)


# -- concurrency -----------------------------------------------------------


def test_idle_machine_admits(root):
    admission = decide(view(), snap(), make_config(root))
    assert admission.admit and admission.reasons == ()


def test_second_gpu_heavy_job_is_held_with_a_reason(root):
    admission = decide(view("gpu-heavy"), snap(running={"gpu-heavy": 1}), make_config(root))
    assert not admission.admit
    assert admission.reasons == ("gpu-heavy limit reached (1/1 running)",)


def test_limits_are_per_class_and_configurable(root):
    config = make_config(root, limits={"gpu-heavy": 2, "light": 0})
    assert decide(view("gpu-heavy"), snap(running={"gpu-heavy": 1, "light": 3}), config).admit
    assert not decide(view("light"), snap(), config).admit
    assert decide(view("browser"), snap(running={"gpu-heavy": 1}), make_config(root)).admit


# -- hardware guard --------------------------------------------------------


def test_crossed_gpu_threshold_only_holds_gpu_users(root):
    hot = HardwareReading(5.0, 4000.0, 32000.0, gpus=(GpuReading(0, "GPU", 1000.0, 24000.0, temperature_c=91.0, power_w=300.0),))
    assert decide(view("light"), snap(hardware=hot), make_config(root)).admit
    admission = decide(view("gpu-heavy"), snap(hardware=hot), make_config(root))
    assert not admission.admit
    assert admission.reasons == ("GPU 0 at 91 C is over the 85 C threshold; not admitting new jobs",)


def test_every_crossed_threshold_is_named(root):
    config = make_config(root, hardware={"thresholds": {"gpu_power_w": 250}})
    reading = HardwareReading(97.0, 31000.0, 32000.0, gpus=(GpuReading(0, "GPU", 23500.0, 24000.0, temperature_c=60.0, power_w=300.0),))
    assert over_threshold(reading, config) == [
        "CPU at 97% is over the 90% threshold",
        "RAM at 97% is over the 90% threshold",
        "GPU 0 VRAM at 98% is over the 90% threshold",
        "GPU 0 drawing 300 W is over the 250 W threshold",
    ]


def test_zero_threshold_switches_a_check_off(root):
    config = make_config(root, hardware={"thresholds": {"cpu_percent": 0}})
    busy = HardwareReading(100.0, 4000.0, 32000.0)
    assert decide(view(), snap(hardware=busy), config).admit


def test_job_is_held_when_its_estimate_would_cross_a_threshold(root):
    config = make_config(root, hardware={"estimates": {"gpu-heavy": {"gpu_vram_mb": 8000, "ram_mb": 4000}}})
    reading = HardwareReading(5.0, 26000.0, 32000.0, gpus=(GpuReading(0, "GPU", 15000.0, 24000.0, temperature_c=50.0),))
    admission = decide(view("gpu-heavy"), snap(hardware=reading), config)
    assert not admission.admit
    assert admission.reasons == (
        "starting it would push RAM to 94% (threshold 90%)",
        "starting it would push VRAM to 96% on the least-loaded GPU (threshold 90%)",
    )
    # the same reading is fine for a job class with no estimate
    assert decide(view("light"), snap(hardware=reading), config).admit


def test_projection_uses_the_least_loaded_gpu(root):
    config = make_config(root, hardware={"estimates": {"gpu-heavy": {"gpu_vram_mb": 8000}}})
    reading = HardwareReading(5.0, 4000.0, 32000.0, gpus=(
        GpuReading(0, "A", 20000.0, 24000.0),
        GpuReading(1, "B", 2000.0, 24000.0),
    ))
    assert decide(view("gpu-heavy"), snap(hardware=reading), config).admit


def test_jobs_started_moments_ago_count_toward_the_projection(root):
    config = make_config(root, limits={"gpu-heavy": 2}, hardware={"estimates": {"gpu-heavy": {"gpu_vram_mb": 11000}}})
    # one gpu-heavy job was just admitted; its VRAM is not visible in the reading yet
    admission = decide(view("gpu-heavy"), snap(running={"gpu-heavy": 1}, warming={"gpu-heavy": 1}), config)
    assert admission.reasons == ("starting it would push VRAM to 96% on the least-loaded GPU (threshold 90%)",)
    assert decide(view("gpu-heavy"), snap(running={"gpu-heavy": 1}), config).admit


def test_missing_gpu_readings_skip_gpu_checks_and_say_so_when_the_probe_is_off(root):
    config = make_config(root, hardware={"gpu_probe": "none", "estimates": {"gpu-heavy": {"gpu_vram_mb": 8000}}})
    admission = decide(view("gpu-heavy"), snap(hardware=NO_GPU), config)
    assert admission.admit
    assert admission.notes == ("GPU checks skipped: fake backend without a GPU",)


def test_a_failed_gpu_probe_holds_gpu_jobs_while_a_vram_limit_applies(root):
    config = make_config(root, hardware={"estimates": {"gpu-heavy": {"gpu_vram_mb": 8000}}})
    admission = decide(view("gpu-heavy"), snap(hardware=NO_GPU), config)
    assert not admission.admit
    assert admission.reasons == ("no GPU reading (fake backend without a GPU); the VRAM limits cannot be checked, "
                                 "so GPU work waits",)
    assert decide(view("light"), snap(hardware=NO_GPU), config).admit  # work that wants no GPU still runs


# -- quota windows ---------------------------------------------------------

QUOTA = QuotaWindow(window_minutes=300, anchor=datetime(2026, 1, 5, 0, 0, tzinfo=timezone(timedelta(hours=8))), budget_minutes=120)


def test_window_bounds_repeat_from_the_anchor_in_both_directions():
    anchor_utc = datetime(2026, 1, 4, 16, 0, tzinfo=timezone.utc)
    start, end = window_bounds(QUOTA, anchor_utc + timedelta(minutes=301))
    assert (start, end) == (anchor_utc + timedelta(minutes=300), anchor_utc + timedelta(minutes=600))
    start, end = window_bounds(QUOTA, anchor_utc - timedelta(minutes=1))
    assert (start, end) == (anchor_utc - timedelta(minutes=300), anchor_utc)
    start, _ = window_bounds(QUOTA, anchor_utc)
    assert start == anchor_utc


def test_estimate_prefers_the_card_cap_then_the_lane_default():
    lane = Lane("claude", "claude", quota=QUOTA)
    assert estimate_minutes(Quota(max_minutes=40), lane) == 40
    assert estimate_minutes(Quota(), lane) == 15.0
    assert estimate_minutes(Quota(), Lane("codex", "codex")) == 15.0
    assert estimate_minutes(Quota(), None) == 15.0


def test_overlap_minutes_clips_to_the_window():
    start = NOW
    end = NOW + timedelta(minutes=60)
    assert overlap_minutes(start - timedelta(minutes=30), start + timedelta(minutes=10), start, end) == 10.0
    assert overlap_minutes(end + timedelta(minutes=1), end + timedelta(minutes=5), start, end) == 0.0


def test_job_that_would_run_past_the_budget_is_held(root):
    admission = decide(view(minutes=40), snap(quota={"claude": window(used=100)}), make_config(root))
    assert not admission.admit
    assert "needs about 40 min but lane claude has 20 of 120 min left" in admission.summary
    assert "resets 2026-01-05T15:20" in admission.summary
    assert decide(view(minutes=20), snap(quota={"claude": window(used=100)}), make_config(root)).admit


def test_job_bigger_than_the_whole_budget_says_so(root):
    admission = decide(view(minutes=500), snap(quota={"claude": window(used=0)}), make_config(root))
    assert "more than lane claude's whole window budget of 120 min" in admission.summary


def test_other_lanes_and_ignore_policy_are_not_limited(root):
    snapshot = snap(quota={"claude": window(used=120)})
    assert decide(view(lane="codex", minutes=60), snapshot, make_config(root)).admit
    assert decide(view(policy="ignore", minutes=60), snapshot, make_config(root)).admit


def test_backfill_waits_for_the_tail_of_the_window(root):
    config = make_config(root)
    early = decide(view(policy="backfill", minutes=10), snap(quota={"claude": window(used=50, minutes_left=200)}), config)
    assert not early.admit and "waits for the last 30 min" in early.summary
    late = decide(view(policy="backfill", minutes=10), snap(quota={"claude": window(used=50, minutes_left=20)}), config)
    assert late.admit


def test_backfill_needs_leftover_quota_and_yields_to_normal_jobs(root):
    config = make_config(root)
    tail = window(used=115, minutes_left=20)
    no_leftover = decide(view(policy="backfill", minutes=10), snap(quota={"claude": tail}), config)
    assert "has only 5 min of leftover quota" in no_leftover.summary
    tail = window(used=50, minutes_left=20)
    yielding = decide(view(policy="backfill", minutes=10), snap(quota={"claude": tail}, normal_waiting={"claude": True}), config)
    assert "waits while normal jobs that fit are queued" in yielding.summary


def test_backfill_without_a_window_runs_when_no_normal_job_waits(root):
    config = make_config(root)
    assert decide(view(policy="backfill"), snap(), config).admit
    held = decide(view(policy="backfill"), snap(normal_waiting={"claude": True}), config)
    assert held.reasons == ("backfill job waits while normal jobs are queued on lane claude",)


def test_high_vram_allows_only_non_gpu_work(root):
    config = make_config(root, hardware={"estimates": {"browser": {"gpu_vram_mb": 1}}})
    high = snap(hardware=HardwareReading(4, 1, 100, gpus=(GpuReading(0, "test", 99, 100),)))
    assert decide(view("light"), high, config).admit
    for cls in ("browser", "gpu-heavy"):
        assert "VRAM" in decide(view(cls), high, config).summary
    assert not decide(view("light"), snap(hardware=HardwareReading(98, 1, 100)), config).admit


# -- v1.1: absolute limits (D34) -------------------------------------------


def absolute(root, **thresholds):
    return make_config(root, hardware={"thresholds": thresholds, "estimates": {"gpu-heavy": {"gpu_vram_mb": 4000, "ram_mb": 2000}}})


def test_free_ram_below_the_minimum_holds_every_job(root):
    low = HardwareReading(5.0, 28800.0, 32000.0)  # 90% used: the percent threshold is not crossed
    config = absolute(root, ram_free_mb_min=8192)
    admission = decide(view("light"), snap(hardware=low), config)
    assert admission.reasons == ("free RAM 3200 MB is below the 8192 MB minimum; not admitting new jobs",)
    assert decide(view("light"), snap(hardware=low), make_config(root)).admit  # 0 = off


def test_used_vram_above_the_maximum_holds_only_gpu_jobs(root):
    idle_card = HardwareReading(5.0, 4000.0, 32000.0, gpus=(GpuReading(0, "GPU", 7000.0, 16000.0),))
    config = absolute(root, gpu_vram_used_mb_max=6000)
    assert decide(view("light"), snap(hardware=idle_card), config).admit
    admission = decide(view("gpu-heavy"), snap(hardware=idle_card), config)
    assert admission.reasons == ("GPU 0 VRAM used 7000 MB is over the 6000 MB maximum; not admitting new jobs",)


def test_absolute_projections_count_the_estimate_and_warming_jobs(root):
    config = absolute(root, gpu_vram_used_mb_max=6000, ram_free_mb_min=8192)
    reading = HardwareReading(5.0, 20000.0, 32000.0, gpus=(
        GpuReading(0, "A", 5000.0, 24000.0),
        GpuReading(1, "B", 1500.0, 24000.0),
    ))
    assert decide(view("gpu-heavy"), snap(hardware=reading), config).admit  # GPU 1 has room, 10000 MB RAM left
    admission = decide(view("gpu-heavy"), snap(hardware=reading, warming={"gpu-heavy": 1}), config)
    assert admission.reasons == (
        "starting it would leave 8000 MB of free RAM (minimum 8192 MB)",
        "starting it would push used VRAM to 9500 MB on the least-loaded GPU (maximum 6000 MB)",
    )


def test_averaged_cpu_is_used_when_the_backend_keeps_one(root):
    config = absolute(root, cpu_avg_percent_max=85, cpu_percent=0)
    spike = HardwareReading(99.0, 4000.0, 32000.0, cpu_avg_percent=60.0)
    steady = HardwareReading(70.0, 4000.0, 32000.0, cpu_avg_percent=92.0)
    single = HardwareReading(88.0, 4000.0, 32000.0)
    assert decide(view(), snap(hardware=spike), config).admit
    assert decide(view(), snap(hardware=steady), config).reasons == (
        "average CPU 92% is over the 85% maximum; not admitting new jobs",
    )
    assert "average CPU 88%" in decide(view(), snap(hardware=single), config).summary


def test_free_disk_below_the_minimum_holds_and_a_missing_reading_is_noted(root):
    config = absolute(root, disk_free_mb_min=1024)
    full = HardwareReading(5.0, 4000.0, 32000.0, disk_free_mb=500.0)
    assert decide(view(), snap(hardware=full), config).reasons == (
        "free disk 500 MB is below the 1024 MB minimum; not admitting new jobs",
    )
    unknown = decide(view(), snap(hardware=IDLE), config)
    assert unknown.admit and unknown.notes == ("disk check skipped: no free-space reading",)


def test_percent_and_absolute_limits_are_all_named(root):
    config = absolute(root, ram_free_mb_min=8192, gpu_vram_used_mb_max=6000)
    reading = HardwareReading(97.0, 31000.0, 32000.0, gpus=(GpuReading(0, "GPU", 23500.0, 24000.0),))
    assert over_threshold(reading, config) == [
        "CPU at 97% is over the 90% threshold",
        "RAM at 97% is over the 90% threshold",
        "free RAM 1000 MB is below the 8192 MB minimum",
        "GPU 0 VRAM at 98% is over the 90% threshold",
        "GPU 0 VRAM used 23500 MB is over the 6000 MB maximum",
    ]


# -- v1.1: hard caps as a pure function ------------------------------------


def running_view(lane, minutes=20.0, started=NOW):
    return JobView(id=f"run-{lane}", lane=lane, resource_class="light", window_policy="normal",
                   estimate_minutes=minutes, started_at=started)


def test_cap_reasons_lists_every_binding_cap_in_order(root):
    from trefoil.scheduler import cap_reasons

    config = make_config(
        root,
        accounts={"shared": {"max_parallel": 1, "budget_minutes": 60}},
        lanes={"a": {"adapter": "fake", "account": "shared", "max_parallel": 1, "enabled": False, "cost_weight": 2},
               "b": {"adapter": "fake", "account": "shared"}},
    )
    job = view(lane="a", minutes=20.0)
    assert cap_reasons(job, [], config, NOW) == ("lane a disabled",)
    reasons = cap_reasons(job, [running_view("a")], config, NOW)
    assert reasons[:3] == ("lane a disabled", "lane a max_parallel 1 reached", "account shared max_parallel 1 reached")
    assert reasons[3].startswith("account shared has 20 weighted min left (resets ")
    assert cap_reasons(view(lane="unknown"), [running_view("a")], config, NOW) == ()
    assert cap_reasons(view(lane="claude"), [running_view("a")], config, NOW) == ()


def test_cap_reasons_weighs_finished_runs_and_reservations(root):
    from trefoil.scheduler import cap_reasons

    config = make_config(
        root,
        accounts={"shared": {"budget_minutes": 60, "window_minutes": 300, "anchor": "2026-01-05T10:00:00+00:00"}},
        lanes={"a": {"adapter": "fake", "account": "shared", "cost_weight": 2},
               "b": {"adapter": "fake", "account": "shared"}},
    )
    finished = {"b": [(NOW - timedelta(minutes=30), NOW - timedelta(minutes=10))]}
    runs = lambda lane, since: finished.get(lane, [])  # noqa: E731
    assert cap_reasons(view(lane="b", minutes=20.0), [], config, NOW, runs) == ()
    # 20 spent on b, plus a running job on a reserving 2 x 15 = 30 weighted minutes: 10 left
    held = cap_reasons(view(lane="b", minutes=20.0), [running_view("a", minutes=15.0)], config, NOW, runs)
    assert held == ("account shared has 10 weighted min left (resets 2026-01-05T15:00:00+00:00)",)
    assert cap_reasons(view(lane="b", minutes=10.0), [running_view("a", minutes=15.0)], config, NOW, runs) == ()
