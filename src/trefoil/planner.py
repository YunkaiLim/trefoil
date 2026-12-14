"""The planner: an effort tier and a place in the queue for every waiting job, from the
remaining quota and the time to each reset (GOVERNOR.md section 4, REQUIREMENTS v1.1 item 2).

It works in this order and explains every step:

1. **Hard caps** are never touched. Lane and account caps (``scheduler.cap_reasons``) are
   reported and push a job back in the order; an owner's effort cap only ever lowers a tier.
2. **Quota.** A lane with little quota left lowers each non-critical job by one tier. A
   window that resets soon with much of it unused gives a ``Suggestion`` (``suggestions``),
   never an automatic upgrade.
3. **Full power**, when the owner turned it on, puts each job at its lane's top allowed tier,
   still under the task type's ceiling.

``plan`` and ``suggestions`` are pure: the caller passes the jobs, the quota states and the
time. Settings live in ``[effort.planner]``::

    [effort.planner]
    low_quota_percent = 20       # below this share of the window left, lower non-critical jobs one tier
    suggest_reset_minutes = 60   # a window resetting within this many minutes...
    suggest_unused_percent = 20  # ...with more than this share unused gives a suggestion
    critical_priority = 10       # jobs at this priority or above are never lowered (optional)
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from trefoil.config import Config, load_extension_table
from trefoil.effort import EFFORTS, EffortError, EffortRules, clamp, lower, rank, tier, top_effort
from trefoil.power import PowerState
from trefoil.quota import QuotaState
from trefoil.scheduler import FinishedRuns, JobView, cap_reasons

__all__ = ["Plan", "PlanJob", "PlannerSettings", "Suggestion", "load_settings", "plan", "suggestions"]


@dataclass(frozen=True)
class PlannerSettings:
    low_quota_percent: float = 20.0
    suggest_reset_minutes: float = 60.0
    suggest_unused_percent: float = 20.0
    critical_priority: int | None = None

    @classmethod
    def from_table(cls, table: Mapping[str, Any]) -> "PlannerSettings":
        """Validate ``[effort.planner]``. Raises ``EffortError`` listing every problem."""
        problems: list[str] = []
        if not isinstance(table, Mapping):
            raise EffortError(["[effort.planner] must be a table"])
        known = {"low_quota_percent", "suggest_reset_minutes", "suggest_unused_percent", "critical_priority"}
        problems.extend(f"[effort.planner] unknown key {key!r}" for key in table if key not in known)
        values: dict[str, Any] = {}
        for key, upper in (("low_quota_percent", 100), ("suggest_reset_minutes", None), ("suggest_unused_percent", 100)):
            if key not in table:
                continue
            value = table[key]
            if not _is_number(value) or value < 0 or (upper is not None and value > upper):
                bound = f"between 0 and {upper}" if upper is not None else "of 0 or more"
                problems.append(f"[effort.planner] {key} must be a number {bound}")
            else:
                values[key] = float(value)
        if "critical_priority" in table:
            value = table["critical_priority"]
            if not isinstance(value, int) or isinstance(value, bool):
                problems.append("[effort.planner] critical_priority must be a whole number")
            else:
                values["critical_priority"] = value
        if problems:
            raise EffortError(problems)
        return cls(**values)


def load_settings(root: Path) -> PlannerSettings:
    """Read ``[effort.planner]`` from ``<root>/trefoil.toml`` (defaults when absent)."""
    return PlannerSettings.from_table(load_extension_table(root, "effort").get("planner", {}))


@dataclass(frozen=True)
class PlanJob:
    """What the planner needs to know about one waiting job."""

    id: str
    lane: str
    task_type: str | None = None
    brief: str = ""
    effort: str | None = None  # a stated tier (EFFORT file or card); None lets ``effort.tier`` choose
    effort_reason: str = ""  # where the stated tier came from, e.g. "card"
    priority: int = 0
    critical: bool = False  # never lowered for quota
    blocked_by: tuple[str, ...] = ()  # unfinished dependencies
    resource_class: str = "light"
    window_policy: str = "normal"
    estimate_minutes: float = 15.0


@dataclass(frozen=True)
class Plan:
    job_id: str
    effort: str
    reasons: tuple[str, ...]  # never empty
    order: int  # 1 is the first to start
    held_by: tuple[str, ...] = ()  # hard caps holding the job now; the planner never changes them

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)


@dataclass(frozen=True)
class Suggestion:
    lane: str
    minutes_to_reset: float
    unused_minutes: float
    unused_percent: float
    job_ids: tuple[str, ...]  # ready jobs already on that lane
    message: str


def plan(
    jobs: Sequence[PlanJob],
    quota_states: Mapping[str, QuotaState],
    now: datetime,
    config: Config,
    *,
    rules: EffortRules | None = None,
    settings: PlannerSettings | None = None,
    power: PowerState | None = None,
    running: Sequence[JobView] = (),
    finished_runs: FinishedRuns = lambda lane, since: (),
) -> list[Plan]:
    """A tier and a queue position for each job, in queue order. Order: jobs whose
    dependencies are done, then jobs no hard cap holds, then higher priority, then lanes
    under less quota pressure (share of the window used), then the given order."""
    rules = rules or EffortRules()
    settings = settings or PlannerSettings()
    full_power = power is not None and power.active(now)
    choices: list[tuple[PlanJob, str, tuple[str, ...], tuple[str, ...]]] = []
    for job in jobs:
        effort, reasons = _effort_for(job, quota_states.get(job.lane), now, rules, settings, power if full_power else None)
        held = cap_reasons(_view(job), running, config, now, finished_runs)
        if job.blocked_by:
            reasons = (*reasons, f"waits for {', '.join(job.blocked_by)}")
        choices.append((job, effort, reasons, held))

    def key(item: tuple[int, tuple[PlanJob, str, tuple[str, ...], tuple[str, ...]]]):
        index, (job, _, _, held) = item
        return (bool(job.blocked_by), bool(held), -job.priority, _pressure(quota_states.get(job.lane)), index)

    ordered = sorted(enumerate(choices), key=key)
    return [Plan(job.id, effort, reasons, position, held)
            for position, (_, (job, effort, reasons, held)) in enumerate(ordered, 1)]


def suggestions(
    quota_states: Mapping[str, QuotaState],
    jobs: Iterable[PlanJob],
    now: datetime,
    settings: PlannerSettings | None = None,
) -> list[Suggestion]:
    """Windows that reset within ``suggest_reset_minutes`` with more than
    ``suggest_unused_percent`` of their budget unused. Advice only: nothing is upgraded."""
    settings = settings or PlannerSettings()
    jobs = list(jobs)
    found: list[Suggestion] = []
    for lane, state in sorted(quota_states.items()):
        if state.budget_minutes <= 0:
            continue
        to_reset = state.minutes_to_reset(now)
        unused = 100.0 * state.remaining_minutes / state.budget_minutes
        if to_reset > settings.suggest_reset_minutes or unused <= settings.suggest_unused_percent:
            continue
        ready = tuple(job.id for job in jobs if job.lane == lane and not job.blocked_by)
        work = f"{len(ready)} ready job(s) are already on it" if ready else "no ready job is on it"
        message = (
            f"lane {lane} resets in {to_reset:.0f} min with {unused:.0f}% ({state.remaining_minutes:.0f} min) "
            f"of its quota unused; {work}. Consider routing eligible work there before {state.window_end.isoformat()} "
            f"(advice only: no tier or route was changed)"
        )
        found.append(Suggestion(lane, to_reset, state.remaining_minutes, unused, ready, message))
    return found


def _effort_for(
    job: PlanJob,
    state: QuotaState | None,
    now: datetime,
    rules: EffortRules,
    settings: PlannerSettings,
    power: PowerState | None,
) -> tuple[str, tuple[str, ...]]:
    lane = rules.lane(job.lane)
    if power is not None:
        top = top_effort(lane, now)
        reasons = [power.describe(), *top.reasons]
        effort = top.effort
        ceiling = rules.ceilings.get(job.task_type or "")
        if ceiling and rank(effort) > rank(ceiling):
            reasons.append(f"task type {job.task_type} is capped at {ceiling}: lowered from {effort}")
            effort = ceiling
            clamped = clamp(effort, lane, now)  # the ceiling may be a tier the lane does not accept
            if rank(clamped.effort) <= rank(ceiling):
                reasons.extend(clamped.reasons)
                effort = clamped.effort
            else:
                reasons.append(f"lane {job.lane} accepts no tier at or below the ceiling {ceiling} "
                               f"({', '.join(lane.efforts)}); kept at {ceiling}")
        return effort, tuple(reasons)

    if job.effort is not None and job.effort in EFFORTS:
        stated = clamp(job.effort, lane, now)
        reasons = [f"{job.effort} as stated" + (f" ({job.effort_reason})" if job.effort_reason else ""), *stated.reasons]
        effort = stated.effort
    else:
        chosen = tier(job.brief, job.task_type, lane, rules, now)
        reasons = list(chosen.reasons)
        if job.effort is not None:
            reasons.insert(0, f"ignored unknown stated effort {job.effort!r}")
        effort = chosen.effort

    if state is not None and state.budget_minutes > 0:
        left = 100.0 * state.remaining_minutes / state.budget_minutes
        if left < settings.low_quota_percent:
            low = (f"lane {job.lane} has {left:.0f}% of its quota left ({state.remaining_minutes:.0f} min, "
                   f"resets {state.window_end.isoformat()})")
            critical = job.critical or (settings.critical_priority is not None and job.priority >= settings.critical_priority)
            if critical:
                reasons.append(f"{low}; critical job, not lowered")
            else:
                lowered = lower(effort, lane)
                if lowered != effort:
                    reasons.append(f"{low}: lowered from {effort} to {lowered}")
                    effort = lowered
                else:
                    reasons.append(f"{low}; already at the lowest tier")
    return effort, tuple(reasons)


def _pressure(state: QuotaState | None) -> float:
    """Share of the window's budget already used (0 when unknown)."""
    if state is None or state.budget_minutes <= 0:
        return 0.0
    return min(1.0, state.used_minutes / state.budget_minutes)


def _view(job: PlanJob) -> JobView:
    return JobView(id=job.id, lane=job.lane, resource_class=job.resource_class, window_policy=job.window_policy,
                   estimate_minutes=job.estimate_minutes)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)

