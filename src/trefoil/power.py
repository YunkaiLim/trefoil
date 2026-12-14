"""Full power mode: every lane at its top allowed tier, for a limited time (D40).

It starts only with the exact confirmation phrase typed by the owner, it is logged with
who, when and until when, and it ends by itself at ``until``. It never lifts an owner's
cap: the top allowed tier of a lane is its highest accepted tier under any cap in effect
(``effort.top_effort``), and it raises no parallel or account cap.

State lives in ``<state dir>/power.json``; every start, stop and end is appended to
``<state dir>/power.jsonl``. A state file that cannot be read counts as "off".
"""

from __future__ import annotations

import getpass
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trefoil.effort import EffortChoice, EffortRules, clamp, top_effort
from trefoil.timeutil import Clock, from_iso, to_iso, utcnow

__all__ = ["CONFIRM_PHRASE", "FullPower", "PowerError", "PowerState", "parse_until"]

CONFIRM_PHRASE = "I confirm full power"
STATE_FILE = "power.json"
LOG_FILE = "power.jsonl"

_DURATION = re.compile(r"(?:(\d+(?:\.\d+)?)h)?\s*(?:(\d+(?:\.\d+)?)m(?:in)?)?", re.IGNORECASE)


class PowerError(ValueError):
    """Full power could not start: wrong confirmation or an unusable end time."""


@dataclass(frozen=True)
class PowerState:
    who: str
    started_at: datetime
    until: datetime
    confirmation: str = CONFIRM_PHRASE

    def active(self, now: datetime) -> bool:
        return self.started_at <= now < self.until

    def describe(self) -> str:
        return f"full power until {to_iso(self.until)} (confirmed by {self.who} at {to_iso(self.started_at)})"

    def to_dict(self) -> dict[str, Any]:
        return {"who": self.who, "started_at": to_iso(self.started_at), "until": to_iso(self.until),
                "confirmation": self.confirmation}

    @classmethod
    def from_dict(cls, data: Any) -> "PowerState":
        return cls(who=str(data["who"]), started_at=from_iso(data["started_at"]), until=from_iso(data["until"]),
                   confirmation=str(data.get("confirmation", "")))


def parse_until(value: str | datetime | timedelta, now: datetime) -> datetime:
    """An end time from a duration (``"2h"``, ``"90m"``, ``"1h30m"``, a ``timedelta``) or an
    ISO date-time with a UTC offset. It must lie after ``now``."""
    if isinstance(value, timedelta):
        until = now + value
    elif isinstance(value, datetime):
        if value.tzinfo is None:
            raise PowerError("the end time needs a UTC offset")
        until = value
    elif isinstance(value, str):
        text = value.strip()
        match = _DURATION.fullmatch(text)
        if text and match and (match.group(1) or match.group(2)):
            until = now + timedelta(hours=float(match.group(1) or 0), minutes=float(match.group(2) or 0))
        else:
            try:
                until = from_iso(text)
            except ValueError:
                raise PowerError(
                    f"cannot read the end time {value!r}; use a duration such as 2h or 90m, "
                    "or a date-time with a UTC offset"
                ) from None
    else:
        raise PowerError(f"cannot read the end time {value!r}")
    if until <= now:
        raise PowerError(f"the end time {to_iso(until)} is not in the future")
    return until


class FullPower:
    """The full power switch of one project (its state directory)."""

    def __init__(self, state_dir: Path, rules: EffortRules | None = None, clock: Clock = utcnow):
        self.state_dir = Path(state_dir)
        self.rules = rules or EffortRules()
        self.clock = clock

    @property
    def state_path(self) -> Path:
        return self.state_dir / STATE_FILE

    @property
    def log_path(self) -> Path:
        return self.state_dir / LOG_FILE

    def start(self, until: str | datetime | timedelta, confirm_text: str, *, who: str | None = None) -> PowerState:
        """Turn full power on until ``until``. ``confirm_text`` must be exactly
        ``CONFIRM_PHRASE`` (surrounding spaces aside), as typed by the owner."""
        now = self.clock()
        if not isinstance(confirm_text, str) or confirm_text.strip() != CONFIRM_PHRASE:
            self._log({"event": "refused", "at": to_iso(now), "who": who or _whoami(),
                       "why": "confirmation phrase did not match"})
            raise PowerError(f"full power needs the exact confirmation {CONFIRM_PHRASE!r}")
        end = parse_until(until, now)
        state = PowerState(who=who or _whoami(), started_at=now, until=end, confirmation=confirm_text.strip())
        previous = self.state()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        temp = self.state_path.with_suffix(".tmp")
        temp.write_text(json.dumps(state.to_dict(), indent=2) + "\n", encoding="utf-8")
        os.replace(temp, self.state_path)
        entry = {"event": "start", "at": to_iso(now), **state.to_dict()}
        if previous is not None and previous.active(now):
            entry["replaces_until"] = to_iso(previous.until)
        self._log(entry)
        return state

    def stop(self, *, who: str | None = None) -> bool:
        """Turn full power off by hand. Returns whether it was on."""
        now = self.clock()
        state = self.state()
        was_on = state is not None and state.active(now)
        if state is not None and not was_on:
            self.sweep(now)
        self._clear()
        if was_on:
            self._log({"event": "stop", "at": to_iso(now), "who": who or _whoami(), "until": to_iso(state.until)})
        return was_on

    def state(self) -> PowerState | None:
        """The recorded state, whether or not it has ended; None when absent or unreadable."""
        try:
            return PowerState.from_dict(json.loads(self.state_path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def status(self, now: datetime | None = None) -> PowerState | None:
        """The state when full power is on at ``now``, else None."""
        state = self.state()
        moment = now or self.clock()
        return state if state is not None and state.active(moment) else None

    def active(self, now: datetime | None = None) -> bool:
        return self.status(now) is not None

    def sweep(self, now: datetime | None = None) -> PowerState | None:
        """Record that a mode past its end has ended by itself and remove its state file.
        Returns the ended state, or None. ``active`` is already false after ``until``."""
        moment = now or self.clock()
        state = self.state()
        if state is None or moment < state.until:
            return None
        self._clear()
        self._log({"event": "ended", "at": to_iso(moment), "who": state.who, "until": to_iso(state.until)})
        return state

    def effective_effort(self, lane: str, requested: str, now: datetime | None = None) -> EffortChoice:
        """The tier ``lane`` runs a job at: the lane's top allowed tier while full power is
        on, else ``requested`` under the lane's caps. Always gives reasons."""
        moment = now or self.clock()
        settings = self.rules.lane(lane)
        state = self.status(moment)
        if state is not None:
            top = top_effort(settings, moment)
            return EffortChoice(top.effort, (state.describe(), *top.reasons))
        clamped = clamp(requested, settings, moment)
        return EffortChoice(clamped.effort, clamped.reasons or (f"full power is off: {requested} as requested",))

    def _clear(self) -> None:
        try:
            self.state_path.unlink()
        except FileNotFoundError:
            pass

    def _log(self, entry: dict[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _whoami() -> str:
    try:
        return getpass.getuser() or "unknown"
    except Exception:  # getpass raises several error types when no user name is set
        return "unknown"
