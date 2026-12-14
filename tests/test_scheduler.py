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


def test_missing_gpu_readings_skip_gpu_checks_and_say_so(root):
    config = make_config(root, hardware={"estimates": {"gpu-heavy": {"gpu_vram_mb": 8000}}})
    admission = decide(view("gpu-heavy"), snap(hardware=NO_GPU), config)
    assert admission.admit
    assert admission.notes == ("GPU checks skipped: fake backend without a GPU",)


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
