"""Quota-window arithmetic. Pure functions over configured windows and recorded run times."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from trefoil.cards import Quota
from trefoil.config import Lane, QuotaWindow

FALLBACK_JOB_MINUTES = 15.0


@dataclass(frozen=True)
class QuotaState:
    """Where one lane stands in its current quota window."""

    lane: str
    window_start: datetime
    window_end: datetime
    budget_minutes: float
    used_minutes: float
    backfill_minutes: float
    source: str = "trefoil"  # "trefoil": Trefoil's own run time; "cli": the vendor CLI's figure

    @property
    def remaining_minutes(self) -> float:
        return max(0.0, self.budget_minutes - self.used_minutes)

    def minutes_to_reset(self, now: datetime) -> float:
        return max(0.0, (self.window_end - now).total_seconds() / 60.0)


def window_bounds(window: QuotaWindow, now: datetime) -> tuple[datetime, datetime]:
    """The window containing ``now``. Windows repeat every ``window_minutes`` from the anchor,
    in both directions, so the anchor may be any known reset instant."""
    length = timedelta(minutes=window.window_minutes)
    index = math.floor((now - window.anchor) / length)
    start = window.anchor + index * length
    return start, start + length


def estimate_minutes(quota: Quota, lane: Lane | None) -> float:
    """How long a job is assumed to run: its own cap, else the lane's default."""
    if quota.max_minutes is not None:
        return quota.max_minutes
    if lane is not None and lane.quota is not None:
        return lane.quota.default_job_minutes
    return FALLBACK_JOB_MINUTES


def overlap_minutes(start: datetime, end: datetime, window_start: datetime, window_end: datetime) -> float:
    """Minutes of ``[start, end]`` that fall inside the window."""
    latest_start = max(start, window_start)
    earliest_end = min(end, window_end)
    return max(0.0, (earliest_end - latest_start).total_seconds() / 60.0)
