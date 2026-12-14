"""Admission control: may this queued job start now, and if not, why not.

``decide`` is a pure function. Everything it needs arrives in a ``Snapshot``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from trefoil.config import Config
from trefoil.hardware.base import HardwareReading
from trefoil.quota import QuotaState, overlap_minutes, window_bounds

FinishedRuns = Callable[[str, datetime], Iterable[tuple[datetime, datetime]]]


@dataclass(frozen=True)
class JobView:
    """The parts of a job the scheduler looks at."""

    id: str
    lane: str
    resource_class: str
    window_policy: str
    estimate_minutes: float
    started_at: datetime | None = None  # set for running jobs


@dataclass(frozen=True)
class Snapshot:
    now: datetime
    running: Mapping[str, int]  # resource class -> jobs running
    hardware: HardwareReading
    quota: Mapping[str, QuotaState] = field(default_factory=dict)  # lane -> window state
    normal_waiting: Mapping[str, bool] = field(default_factory=dict)  # lane -> a normal job that fits is queued
    warming: Mapping[str, int] = field(default_factory=dict)  # resource class -> jobs started moments ago


@dataclass(frozen=True)
class Admission:
    admit: bool
    reasons: tuple[str, ...] = ()  # why not, when held
    notes: tuple[str, ...] = ()  # checks that could not be made

    @property
    def summary(self) -> str:
        return "; ".join(self.reasons)


def decide(job: JobView, snapshot: Snapshot, config: Config) -> Admission:
    reasons: list[str] = []
    notes: list[str] = []

    limit = config.limits.get(job.resource_class, 0)
    running = snapshot.running.get(job.resource_class, 0)
    if running >= limit:
        reasons.append(f"{job.resource_class} limit reached ({running}/{limit} running)")

    reasons.extend(_hardware_reasons(job, snapshot, config, notes))
    reasons.extend(_quota_reasons(job, snapshot))
    return Admission(admit=not reasons, reasons=tuple(reasons), notes=tuple(notes))


def cap_reasons(
    job: JobView,
    running: Sequence[JobView],
    config: Config,
    now: datetime,
    finished_runs: FinishedRuns = lambda lane, since: (),
) -> tuple[str, ...]:
    """Owner-set hard caps that hold ``job``, in order: a disabled lane, the lane's
    ``max_parallel``, its account's ``max_parallel`` and the account's weighted budget.

    Pure: ``running`` holds views of the running jobs (with ``started_at``) and
    ``finished_runs(lane, since)`` yields ``(start, end)`` of finished runs. Nothing on
    a card can raise these caps. An unknown lane has no caps here."""
    lane = config.lane(job.lane)
    if lane is None:
        return ()
    reasons: list[str] = []
    if not lane.enabled:
        reasons.append(f"lane {job.lane} disabled")
    if lane.max_parallel and sum(other.lane == job.lane for other in running) >= lane.max_parallel:
        reasons.append(f"lane {job.lane} max_parallel {lane.max_parallel} reached")
    if not lane.account:
        return tuple(reasons)
    account = config.accounts[lane.account]
    members = {name: member for name, member in config.lanes.items() if member.account == lane.account}
    sharing = [other for other in running if other.lane in members]
    if account.max_parallel and len(sharing) >= account.max_parallel:
        reasons.append(f"account {lane.account} max_parallel {account.max_parallel} reached")
    if account.quota:
        start, end = window_bounds(account.quota, now)
        spent = sum(
            member.cost_weight * overlap_minutes(begin, finish, start, end)
            for name, member in members.items() for begin, finish in finished_runs(name, start)
        )
        reserved = sum(
            members[other.lane].cost_weight
            * max(other.estimate_minutes, overlap_minutes(other.started_at or now, now, start, end))
            for other in sharing
        )
        left = max(0, account.quota.budget_minutes - spent - reserved)
        # A spare-slot probe has no job estimate yet. An empty account still holds it.
        if left <= 0 or job.estimate_minutes * lane.cost_weight > left:
            reasons.append(f"account {lane.account} has {left:g} weighted min left (resets {end.isoformat()})")
    return tuple(reasons)


def over_threshold(reading: HardwareReading, config: Config, *, check_gpu: bool = True) -> list[str]:
    """Readings that are already past a configured threshold. GPU limits are checked
    only with ``check_gpu`` (jobs that want a GPU)."""
    limits = config.thresholds
    over: list[str] = []
    if limits.cpu_percent and reading.cpu_percent > limits.cpu_percent:
        over.append(f"CPU at {reading.cpu_percent:.0f}% is over the {limits.cpu_percent:.0f}% threshold")
    if limits.cpu_avg_percent_max:
        average = reading.cpu_avg_percent if reading.cpu_avg_percent is not None else reading.cpu_percent
        if average > limits.cpu_avg_percent_max:
            over.append(f"average CPU {average:.0f}% is over the {limits.cpu_avg_percent_max:.0f}% maximum")
    if limits.ram_percent and reading.ram_percent > limits.ram_percent:
        over.append(f"RAM at {reading.ram_percent:.0f}% is over the {limits.ram_percent:.0f}% threshold")
    if limits.ram_free_mb_min and reading.ram_total_mb > 0 and reading.ram_free_mb < limits.ram_free_mb_min:
        over.append(f"free RAM {reading.ram_free_mb:.0f} MB is below the {limits.ram_free_mb_min:.0f} MB minimum")
    if limits.disk_free_mb_min and reading.disk_free_mb is not None and reading.disk_free_mb < limits.disk_free_mb_min:
        over.append(f"free disk {reading.disk_free_mb:.0f} MB is below the {limits.disk_free_mb_min:.0f} MB minimum")
    if not check_gpu:
        return over
    for gpu in reading.gpus:
        label = f"GPU {gpu.index}"
        if limits.gpu_vram_percent and gpu.vram_percent > limits.gpu_vram_percent:
            over.append(f"{label} VRAM at {gpu.vram_percent:.0f}% is over the {limits.gpu_vram_percent:.0f}% threshold")
        if limits.gpu_vram_used_mb_max and gpu.vram_used_mb > limits.gpu_vram_used_mb_max:
            over.append(
                f"{label} VRAM used {gpu.vram_used_mb:.0f} MB is over the {limits.gpu_vram_used_mb_max:.0f} MB maximum"
            )
        if limits.gpu_temperature_c and gpu.temperature_c is not None and gpu.temperature_c > limits.gpu_temperature_c:
            over.append(f"{label} at {gpu.temperature_c:.0f} C is over the {limits.gpu_temperature_c:.0f} C threshold")
        if limits.gpu_power_w and gpu.power_w is not None and gpu.power_w > limits.gpu_power_w:
            over.append(f"{label} drawing {gpu.power_w:.0f} W is over the {limits.gpu_power_w:.0f} W threshold")
    return over


def _hardware_reasons(job: JobView, snapshot: Snapshot, config: Config, notes: list[str]) -> list[str]:
    reading = snapshot.hardware
    estimate = config.estimate(job.resource_class)
    wants_gpu = estimate.gpu_vram_mb > 0 or job.resource_class == "gpu-heavy"
    over = over_threshold(reading, config, check_gpu=wants_gpu)
    if over:
        return [f"{item}; not admitting new jobs" for item in over]
    limits = config.thresholds
    if limits.disk_free_mb_min and reading.disk_free_mb is None:
        notes.append("disk check skipped: no free-space reading")

    # Projected load: this job's class estimate, plus the estimates of jobs that
    # started moments ago and whose load is not visible in the reading yet.
    pending_ram = estimate.ram_mb
    pending_vram = estimate.gpu_vram_mb
    for resource_class, count in snapshot.warming.items():
        warming = config.estimate(resource_class)
        pending_ram += warming.ram_mb * count
        pending_vram += warming.gpu_vram_mb * count

    reasons: list[str] = []
    if limits.ram_percent and estimate.ram_mb > 0 and reading.ram_total_mb > 0:
        projected = 100.0 * (reading.ram_used_mb + pending_ram) / reading.ram_total_mb
        if projected > limits.ram_percent:
            reasons.append(
                f"starting it would push RAM to {projected:.0f}% (threshold {limits.ram_percent:.0f}%)"
            )
    if limits.ram_free_mb_min and estimate.ram_mb > 0 and reading.ram_total_mb > 0:
        left = reading.ram_free_mb - pending_ram
        if left < limits.ram_free_mb_min:
            reasons.append(
                f"starting it would leave {left:.0f} MB of free RAM (minimum {limits.ram_free_mb_min:.0f} MB)"
            )
    sized_gpus = [gpu for gpu in reading.gpus if gpu.vram_total_mb > 0]
    if wants_gpu and not sized_gpus:
        limited = bool(limits.gpu_vram_percent or limits.gpu_vram_used_mb_max or estimate.gpu_vram_mb > 0)
        if config.hardware.gpu_probe == "none" or not limited:
            notes.append(f"GPU checks skipped: {reading.gpu_note or 'no GPU readings'}")
        else:  # a failed or timed-out probe is not a free card (D34)
            reasons.append(f"no GPU reading ({reading.gpu_note or 'no GPU readings'}); the VRAM limits cannot be "
                           f"checked, so GPU work waits")
    elif estimate.gpu_vram_mb > 0:
        if limits.gpu_vram_percent:
            projected = min(100.0 * (gpu.vram_used_mb + pending_vram) / gpu.vram_total_mb for gpu in sized_gpus)
            if projected > limits.gpu_vram_percent:
                reasons.append(
                    f"starting it would push VRAM to {projected:.0f}% on the least-loaded GPU "
                    f"(threshold {limits.gpu_vram_percent:.0f}%)"
                )
        if limits.gpu_vram_used_mb_max:
            used = min(gpu.vram_used_mb + pending_vram for gpu in sized_gpus)
            if used > limits.gpu_vram_used_mb_max:
                reasons.append(
                    f"starting it would push used VRAM to {used:.0f} MB on the least-loaded GPU "
                    f"(maximum {limits.gpu_vram_used_mb_max:.0f} MB)"
                )
    return reasons


def _quota_reasons(job: JobView, snapshot: Snapshot) -> list[str]:
    policy = job.window_policy
    if policy == "ignore":
        return []
    state = snapshot.quota.get(job.lane)
    normal_waiting = snapshot.normal_waiting.get(job.lane, False)
    if state is None:
        if policy == "backfill" and normal_waiting:
            return [f"backfill job waits while normal jobs are queued on lane {job.lane}"]
        return []

    resets = state.window_end.isoformat(timespec="minutes")
    need = job.estimate_minutes
    if policy == "normal":
        if need > state.budget_minutes:
            return [
                f"needs about {need:.0f} min, more than lane {job.lane}'s whole window budget of "
                f"{state.budget_minutes:.0f} min; lower quota.max_minutes or raise budget_minutes"
            ]
        if need > state.remaining_minutes:
            return [
                f"needs about {need:.0f} min but lane {job.lane} has {state.remaining_minutes:.0f} of "
                f"{state.budget_minutes:.0f} min left in this quota window (resets {resets})"
            ]
        return []

    # backfill: only the leftovers at the end of a window, and never ahead of normal work
    to_reset = state.minutes_to_reset(snapshot.now)
    if to_reset > state.backfill_minutes:
        return [
            f"backfill job waits for the last {state.backfill_minutes:.0f} min of lane {job.lane}'s "
            f"quota window (resets {resets})"
        ]
    if need > state.remaining_minutes:
        return [
            f"backfill job needs about {need:.0f} min but lane {job.lane} has only "
            f"{state.remaining_minutes:.0f} min of leftover quota"
        ]
    if normal_waiting:
        return [f"backfill job waits while normal jobs that fit are queued on lane {job.lane}"]
    return []
