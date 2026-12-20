"""Full power mode: every lane at its top allowed tier, for a limited time (D40).

It starts only with the exact confirmation phrase typed by the owner, it is logged with
who, when and until when, and it ends by itself at ``until``, which may lie at most
``[power] max_hours`` (default 24) ahead. It never lifts an owner's cap: the top allowed
tier of a lane is its highest accepted tier under any cap in effect (``effort.top_effort``),
and it raises no parallel or account cap. The command line asks for the phrase with a
one-time code at an interactive terminal only (``trefoil power full``), so a script or an
agent's shell cannot turn it on by repeating a phrase it read in the help.

State lives in ``<state dir>/power.json``; every start, stop and end is appended to
``<state dir>/power.jsonl``. A state file that cannot be read counts as "off".
"""

from __future__ import annotations

import getpass
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trefoil.effort import EffortChoice, EffortRules, clamp, top_effort
from trefoil.timeutil import Clock, from_iso, to_iso, utcnow

__all__ = ["CONFIRM_PHRASE", "DEFAULT_MAX_HOURS", "FullPower", "PowerError", "PowerState", "load_max_hours",
           "parse_until"]

CONFIRM_PHRASE = "I confirm full power"
STATE_FILE = "power.json"
LOG_FILE = "power.jsonl"
DEFAULT_MAX_HOURS = 24.0  # full power may be turned on for at most this long at once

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
            try:
                until = now + timedelta(hours=float(match.group(1) or 0), minutes=float(match.group(2) or 0))
            except OverflowError:
                raise PowerError(f"the end time {value!r} is too far ahead") from None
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

    def start(self, until: str | datetime | timedelta, confirm_text: str, *, who: str | None = None,
              max_hours: float | None = DEFAULT_MAX_HOURS) -> PowerState:
        """Turn full power on until ``until``, at most ``max_hours`` ahead (``None``: no cap).
        ``confirm_text`` must be exactly ``CONFIRM_PHRASE`` (surrounding spaces aside), as
        typed by the owner."""
        now = self.clock()
        if not isinstance(confirm_text, str) or confirm_text.strip() != CONFIRM_PHRASE:
            self.refuse("confirmation phrase did not match", who=who)
            raise PowerError(f"full power needs the exact confirmation {CONFIRM_PHRASE!r}")
        end = parse_until(until, now)
        if max_hours is not None and end - now > timedelta(hours=max_hours):
            self.refuse(f"end time {to_iso(end)} is more than {max_hours:g} h ahead", who=who)
            raise PowerError(f"full power can be turned on for at most {max_hours:g} h at once "
                             f"([power] max_hours); {to_iso(end)} is further ahead")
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

    def refuse(self, why: str, *, who: str | None = None) -> None:
        """Log a refused start (wrong confirmation, no terminal, an end time too far ahead)."""
        self._log({"event": "refused", "at": to_iso(self.clock()), "who": who or _whoami(), "why": why})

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


def load_max_hours(root: Path) -> float:
    """``[power] max_hours`` from ``<root>/trefoil.toml`` (default ``DEFAULT_MAX_HOURS``).
    Raises ``PowerError`` listing every problem."""
    from trefoil.config import load_extension_table  # here, so power stays importable on its own

    table = load_extension_table(root, "power")
    problems = [f"[power] unknown key {key!r}" for key in table if key != "max_hours"]
    value = table.get("max_hours", DEFAULT_MAX_HOURS)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        problems.append("[power] max_hours must be a positive number of hours")
    if problems:
        raise PowerError("; ".join(problems))
    return float(value)


def _whoami() -> str:
    try:
        return getpass.getuser() or "unknown"
    except Exception:  # getpass raises several error types when no user name is set
        return "unknown"
