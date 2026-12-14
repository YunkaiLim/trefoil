"""Quota-window arithmetic. Pure functions over configured windows and recorded run times."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from trefoil.cards import Quota
from trefoil.config import Lane, QuotaWindow

FALLBACK_JOB_MINUTES = 15.0
MAX_VENDOR_HOLD = timedelta(days=8)
_DURATION = re.compile(
    r"(?:resets?|try again|retry|available again)\s+(?:in|after)\s+"
    r"(?:(\d+)\s*(?:hours?|hrs?|h)\s*)?(?:(\d+)\s*(?:minutes?|mins?|m)\s*)?"
    r"(?:(\d+)\s*(?:seconds?|secs?|s))?", re.I,
)
_CLOCK = re.compile(r"resets?\s+(?:at\s+)?(\d{1,2}):([0-5]\d)\s*([ap]m)\s*\(([\w+./-]+)\)", re.I)
_ABSOLUTE = re.compile(r"(?:(?:resets?|try again|retry|available again)\s+(?:at|on)|until)\s+(.+)", re.I)


def parse_reset_hint(hint: str, ended: datetime) -> datetime | None:
    """Resolve relative and wall-clock hints at the failure instant. Unzoned ISO means UTC."""
    ended = ended.astimezone(timezone.utc)
    hint = hint.strip().rstrip(".,")
    try:
        if duration := _DURATION.fullmatch(hint):
            hours, minutes, seconds = (int(n or 0) for n in duration.groups())
            total = hours * 3600 + minutes * 60 + seconds
            reset = ended + timedelta(seconds=min(total, MAX_VENDOR_HOLD.total_seconds()))
        elif clock := _CLOCK.fullmatch(hint):
            hour, minute, period, name = clock.groups()
            if not 1 <= int(hour) <= 12:
                return None
            zone = ZoneInfo(name)
            local = ended.astimezone(zone)
            hour24 = int(hour) % 12 + (12 if period.lower() == "pm" else 0)
            wall = local.replace(hour=hour24, minute=int(minute), second=0, microsecond=0)
            # A repeated hour may have two real instants. Skip nonexistent spring clocks.
            for day in (wall, wall + timedelta(days=1)):
                for fold in (0, 1):
                    candidate = day.replace(fold=fold).astimezone(timezone.utc)
                    if candidate > ended and candidate.astimezone(zone) == day:
                        return candidate
            return None
        elif absolute := _ABSOLUTE.fullmatch(hint):
            stamp = absolute[1]
            if not re.match(r"\d{4}-\d\d-\d\d[Tt ]\d\d:\d\d", stamp):
                return None
            reset = datetime.fromisoformat(stamp)
            if reset.tzinfo is None:
                reset = reset.replace(tzinfo=timezone.utc)
            reset = reset.astimezone(timezone.utc)
        else:
            return None
        return min(reset, ended + MAX_VENDOR_HOLD) if reset > ended else None
    except (ValueError, OverflowError, ZoneInfoNotFoundError, OSError):
        return None


def hold_until(lane: Lane | None, ended: datetime, hint: str = "") -> datetime:
    """Both queues use the vendor's reset first, then their existing local policy."""
    if hint and (reset := parse_reset_hint(hint, ended)):
        return reset
    if lane is not None and lane.quota is not None and lane.cooldown_minutes is None:
        return window_bounds(lane.quota, ended)[1]
    return ended + timedelta(minutes=(lane.cooldown_minutes if lane else None) or 15)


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
