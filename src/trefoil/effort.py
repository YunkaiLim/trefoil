"""Effort tiers: which tier a job gets, which model that tier becomes on each lane, and
the checks that keep a tier from turning into something nobody chose (GOVERNOR.md section 4).

Every choice carries its reasons (D37). Nothing here raises an owner's cap, and nothing
lowers a tier without saying so. All functions are pure; ``load_rules`` reads the
``[effort]`` table of ``trefoil.toml``.

Example ``[effort]`` table::

    [effort]
    default = "medium"                # tier when no task type or keyword says otherwise
    premium_models = ["top-model"]    # models that need a lane's approval file on every lane
    streak_limit = 5                  # the 5th release in a row on a lane at one tier is refused...
    streak_window_minutes = 30        # ...inside this many minutes, unless a reason is given
                                      # (both feed the effort-streak guard; [guards] effort_streak and
                                      #  effort_streak_minutes are the same rule, so set one table only)

    [effort.task_types]               # default tier per task type
    translation = "low"
    build = "high"

    [effort.ceilings]                 # highest tier a task type may use
    translation = "medium"

    [[effort.keywords]]               # a matching brief gets this tier (the highest match wins)
    pattern = "(?i)\\barchitecture\\b"
    tier = "xhigh"

    [[effort.size]]                   # brief length: min_chars raises to at least, max_chars lowers to at most
    max_chars = 400
    tier = "low"

    [effort.lanes.premium]
    efforts = ["low", "medium", "high", "xhigh"]                    # tiers the lane accepts (default: all)
    max_effort = "high"                                             # owner cap...
    max_effort_until = "2027-01-01T00:00:00+00:00"                  # ...until this time (no date: permanent)
    models = { low = "small-model", high = "mid-model", xhigh = "top-model" }  # tier -> model, from that tier up
    premium_from = "xhigh"                                          # this tier and above need the approval file
    approval_file = "PREMIUM_OK.txt"                                # default: <LANE>_OK.txt
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any

from trefoil.cards import EFFORTS
from trefoil.config import ConfigError, load_extension_table

__all__ = [
    "EFFORTS",
    "EffortChoice",
    "EffortError",
    "EffortRules",
    "KeywordRule",
    "LaneEffort",
    "ModelChoice",
    "SizeRule",
    "StreakCheck",
    "clamp",
    "effort_problems",
    "fallback_check",
    "lane_cap",
    "load_rules",
    "lower",
    "rank",
    "resolve_model",
    "streak_check",
    "tier",
    "top_effort",
]

DEFAULT_TIER = "medium"
STREAK_LIMIT = 5
STREAK_WINDOW_MINUTES = 30.0


class EffortError(ConfigError):
    """Raised with every problem found in the ``[effort]`` table."""


def rank(effort: str) -> int:
    """Position of a tier in ``EFFORTS`` (low is 0). Raises ``ValueError`` for an unknown tier."""
    try:
        return EFFORTS.index(effort)
    except ValueError:
        raise ValueError(f"unknown effort {effort!r}; expected one of {', '.join(EFFORTS)}") from None


@dataclass(frozen=True)
class KeywordRule:
    pattern: str
    tier: str

    def matches(self, text: str) -> bool:
        return re.search(self.pattern, text) is not None


@dataclass(frozen=True)
class SizeRule:
    """``min_chars`` raises a brief at least that long to at least ``tier``; ``max_chars``
    lowers a brief at most that long to at most ``tier``. Exactly one is set."""

    tier: str
    min_chars: int | None = None
    max_chars: int | None = None


@dataclass(frozen=True)
class LaneEffort:
    """The effort settings of one lane (``[effort.lanes.<name>]``)."""

    name: str
    efforts: tuple[str, ...] = EFFORTS  # tiers the lane accepts, lowest first
    max_effort: str | None = None  # owner cap; with ``max_effort_until`` it ends at that time
    max_effort_until: datetime | None = None
    models: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))  # tier -> model, from that tier up
    premium_models: tuple[str, ...] = ()
    premium_from: str | None = None  # this tier and above need the approval file
    approval_file: str = ""

    @property
    def approval(self) -> str:
        """The approval file a premium model needs on this lane."""
        return self.approval_file or f"{self.name.upper()}_OK.txt"


@dataclass(frozen=True)
class EffortRules:
    """The ``[effort]`` table."""

    default: str = DEFAULT_TIER
    task_types: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    ceilings: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    keywords: tuple[KeywordRule, ...] = ()
    sizes: tuple[SizeRule, ...] = ()
    premium_models: tuple[str, ...] = ()
    streak_limit: int = STREAK_LIMIT
    streak_window_minutes: float = STREAK_WINDOW_MINUTES
    lanes: Mapping[str, LaneEffort] = field(default_factory=lambda: MappingProxyType({}))

    def lane(self, name: str) -> LaneEffort:
        """The lane's settings; a lane without a table accepts every tier and has no cap."""
        return self.lanes.get(name) or LaneEffort(name=name)

    @classmethod
    def from_table(cls, table: Mapping[str, Any]) -> "EffortRules":
        """Validate ``[effort]``. Raises ``EffortError`` listing every problem.
        The ``planner`` sub-table is left to ``planner.PlannerSettings``."""
        problems: list[str] = []
        known = {"default", "task_types", "ceilings", "keywords", "size", "premium_models", "streak_limit",
                 "streak_window_minutes", "lanes", "planner"}
        problems.extend(f"[effort] unknown key {key!r}" for key in table if key not in known)
        default = table.get("default", DEFAULT_TIER)
        if default not in EFFORTS:
            problems.append(f"[effort] default must be one of {', '.join(EFFORTS)} (got {default!r})")
            default = DEFAULT_TIER
        task_types = _tier_map(table, "task_types", problems)
        ceilings = _tier_map(table, "ceilings", problems)
        for task_type, tier_name in task_types.items():
            ceiling = ceilings.get(task_type)
            if ceiling and rank(tier_name) > rank(ceiling):
                problems.append(f"[effort.task_types] {task_type} = {tier_name!r} is above its ceiling {ceiling!r}")
        keywords = _keywords(table.get("keywords", []), problems)
        sizes = _sizes(table.get("size", []), problems)
        premium = _names(table, "premium_models", "[effort]", problems)
        limit = table.get("streak_limit", STREAK_LIMIT)
        if not _is_int(limit) or limit < 2:
            problems.append("[effort] streak_limit must be a whole number of 2 or more")
            limit = STREAK_LIMIT
        window = table.get("streak_window_minutes", STREAK_WINDOW_MINUTES)
        if not _is_number(window) or window <= 0:
            problems.append("[effort] streak_window_minutes must be a positive number")
            window = STREAK_WINDOW_MINUTES
        lanes_raw = table.get("lanes", {})
        lanes: dict[str, LaneEffort] = {}
        if not isinstance(lanes_raw, Mapping):
            problems.append("[effort.lanes] must be a table")
        else:
            for name, raw in lanes_raw.items():
                lane = _lane(name, raw, premium, problems)
                if lane is not None:
                    lanes[name] = lane
        if problems:
            raise EffortError(problems)
        return cls(
            default=default,
            task_types=MappingProxyType(task_types),
            ceilings=MappingProxyType(ceilings),
            keywords=keywords,
            sizes=sizes,
            premium_models=premium,
            streak_limit=limit,
            streak_window_minutes=float(window),
            lanes=MappingProxyType(lanes),
        )


def load_rules(root: Path) -> EffortRules:
    """Read and validate ``[effort]`` from ``<root>/trefoil.toml`` (defaults when absent)."""
    return EffortRules.from_table(load_extension_table(root, "effort"))


# -- choosing a tier ---------------------------------------------------------


@dataclass(frozen=True)
class EffortChoice:
    effort: str
    reasons: tuple[str, ...]  # never empty

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)


def lane_cap(lane: LaneEffort, now: datetime | None = None) -> tuple[str, str] | None:
    """The owner's cap on the lane that is in effect at ``now``, as ``(tier, wording)``.
    A dated cap whose end has passed is gone. Without ``now`` a dated cap counts as in effect."""
    if lane.max_effort is None:
        return None
    if lane.max_effort_until is None:
        return lane.max_effort, f"lane {lane.name} is capped at {lane.max_effort}"
    if now is not None and now >= lane.max_effort_until:
        return None
    return lane.max_effort, f"lane {lane.name} is capped at {lane.max_effort} until {lane.max_effort_until.isoformat()}"


def top_effort(lane: LaneEffort, now: datetime | None = None) -> EffortChoice:
    """The highest tier the lane allows at ``now``: its highest accepted tier, under any owner cap."""
    top = lane.efforts[-1]
    cap = lane_cap(lane, now)
    if cap is not None and rank(cap[0]) < rank(top):
        allowed = [name for name in lane.efforts if rank(name) <= rank(cap[0])]
        if allowed:
            return EffortChoice(allowed[-1], (cap[1],))
        # never above the owner's cap, even when the lane accepts nothing that low
        return EffortChoice(cap[0], (f"{cap[1]}, below every tier it accepts ({', '.join(lane.efforts)})",))
    return EffortChoice(top, (f"{top} is the highest tier lane {lane.name} accepts",))


def clamp(effort: str, lane: LaneEffort, now: datetime | None = None) -> EffortChoice:
    """``effort`` as the lane will run it: lowered to the owner's cap and to a tier the lane
    accepts, never raised (except from below the lane's lowest tier, and never above an owner
    cap in effect). Every change is explained."""
    rank(effort)
    reasons: list[str] = []
    result = effort
    cap = lane_cap(lane, now)
    if cap is not None and rank(result) > rank(cap[0]):
        reasons.append(f"{cap[1]}: lowered from {result} to {cap[0]}")
        result = cap[0]
    if result not in lane.efforts:
        below = [name for name in lane.efforts if rank(name) < rank(result)]
        if below:
            reasons.append(f"lane {lane.name} does not accept {result}: lowered to {below[-1]}")
            result = below[-1]
        elif cap is not None and rank(lane.efforts[0]) > rank(cap[0]):
            reasons.append(f"lane {lane.name} accepts no tier at or below its cap {cap[0]} ({', '.join(lane.efforts)}); "
                           f"kept at {result}, never raised above the cap")
        else:
            reasons.append(f"lane {lane.name} does not accept {result}: raised to {lane.efforts[0]}")
            result = lane.efforts[0]
    return EffortChoice(result, tuple(reasons))


def tier(
    brief_text: str,
    task_type: str | None,
    lane_cfg: LaneEffort | None,
    rules: EffortRules,
    now: datetime | None = None,
) -> EffortChoice:
    """Choose a tier for a job without one: the task type's default (else ``default``),
    adjusted by brief size, then by keywords (the highest matching keyword wins), then
    lowered to the task type's ceiling and to the lane's cap. Always gives reasons."""
    text = brief_text or ""
    reasons: list[str] = []
    if task_type and task_type in rules.task_types:
        current = rules.task_types[task_type]
        reasons.append(f"task type {task_type} defaults to {current}")
    else:
        current = rules.default
        reasons.append(f"default tier {current}" + (f" (no rule for task type {task_type})" if task_type else ""))

    size = len(text.strip())
    for rule in rules.sizes:
        if rule.min_chars is not None and size >= rule.min_chars and rank(current) < rank(rule.tier):
            reasons.append(f"brief is {size} chars (at least {rule.min_chars}): raised from {current} to {rule.tier}")
            current = rule.tier
        elif rule.max_chars is not None and size <= rule.max_chars and rank(current) > rank(rule.tier):
            reasons.append(f"brief is {size} chars (at most {rule.max_chars}): lowered from {current} to {rule.tier}")
            current = rule.tier

    matched = [rule for rule in rules.keywords if rule.matches(text)]
    if matched:
        best = max(matched, key=lambda rule: rank(rule.tier))
        if best.tier != current:
            reasons.append(f"brief matches {best.pattern!r}: {best.tier} instead of {current}")
            current = best.tier
        else:
            reasons.append(f"brief matches {best.pattern!r}: stays {current}")

    ceiling = rules.ceilings.get(task_type or "")
    if ceiling and rank(current) > rank(ceiling):
        reasons.append(f"task type {task_type} is capped at {ceiling}: lowered from {current}")
        current = ceiling

    if lane_cfg is not None:
        clamped = clamp(current, lane_cfg, now)
        reasons.extend(clamped.reasons)
        current = clamped.effort
    return EffortChoice(current, tuple(reasons))


def lower(effort: str, lane: LaneEffort | None = None) -> str:
    """One tier down among the tiers the lane accepts; the lowest stays where it is."""
    accepted = lane.efforts if lane is not None else EFFORTS
    below = [name for name in accepted if rank(name) < rank(effort)]
    return below[-1] if below else effort


def effort_problems(
    effort: str, task_type: str | None, lane_cfg: LaneEffort | None, rules: EffortRules, now: datetime | None = None
) -> list[str]:
    """Why a stated tier must be refused at submit: unknown, above the task type's ceiling,
    above the lane's owner cap, or not accepted by the lane. Empty when it is fine."""
    if effort not in EFFORTS:
        return [f"unknown effort {effort!r}; expected one of {', '.join(EFFORTS)}"]
    problems: list[str] = []
    ceiling = rules.ceilings.get(task_type or "")
    if ceiling and rank(effort) > rank(ceiling):
        problems.append(f"effort {effort} is above the ceiling {ceiling} for task type {task_type}")
    if lane_cfg is not None:
        cap = lane_cap(lane_cfg, now)
        if cap is not None and rank(effort) > rank(cap[0]):
            problems.append(f"effort {effort} is above the cap: {cap[1]}")
        elif effort not in lane_cfg.efforts:
            problems.append(f"lane {lane_cfg.name} does not accept effort {effort} ({', '.join(lane_cfg.efforts)})")
    return problems


# -- streaks -----------------------------------------------------------------


@dataclass(frozen=True)
class StreakCheck:
    ok: bool
    refusal: str = ""  # set when refused
    note: str = ""  # set when a streak was allowed because a reason was given


def streak_check(
    history: Iterable[tuple[datetime, str]],
    effort: str,
    now: datetime,
    window_minutes: float = STREAK_WINDOW_MINUTES,
    limit: int = STREAK_LIMIT,
    reason: str | None = None,
) -> StreakCheck:
    """Refuse the ``limit``-th submission in a row at one tier inside ``window_minutes``
    unless a reason is given (D37). ``history`` holds ``(submitted_at, effort)`` of
    earlier submissions, in any order; only those inside the window count."""
    if not _is_int(limit) or limit < 2:
        raise ValueError("limit must be a whole number of 2 or more")
    if not _is_number(window_minutes) or window_minutes <= 0:
        raise ValueError("window_minutes must be a positive number")
    since = now - timedelta(minutes=window_minutes)
    recent = sorted((at, name) for at, name in history if since <= at <= now)
    run = 0
    for _, name in reversed(recent):
        if name != effort:
            break
        run += 1
    if run + 1 < limit:
        return StreakCheck(ok=True)
    count = run + 1
    if reason and reason.strip():
        return StreakCheck(ok=True, note=f"{count} submissions in a row at {effort} within {window_minutes:g} min, "
                                         f"allowed because: {reason.strip()}")
    return StreakCheck(
        ok=False,
        refusal=f"effort streak: this would be submission {count} in a row at {effort} within {window_minutes:g} min; "
                f"choose the tier per job or give a reason for the same tier",
    )


# -- models and fallbacks ------------------------------------------------------


@dataclass(frozen=True)
class ModelChoice:
    lane: str
    effort: str
    model: str  # empty: the lane has no model map and runs its own configured model
    premium: bool
    approval_file_needed: str | None  # the approval file this choice needs, or None
    reason: str


def resolve_model(lane: str, effort: str, map: Mapping[str, LaneEffort], premium_models: Collection[str] = ()) -> ModelChoice:
    """The concrete model ``effort`` becomes on ``lane``. A lane's ``models`` entry applies
    from its tier up to the next entry, so a tier never borrows a higher tier's model.
    A tier below the lowest entry uses the lowest entry, which is said in the reason."""
    rank(effort)
    settings = map.get(lane) or LaneEffort(name=lane)
    premium_set = set(premium_models) | set(settings.premium_models)
    by_tier_premium = settings.premium_from is not None and rank(effort) >= rank(settings.premium_from)
    if not settings.models:
        premium = by_tier_premium
        reason = f"lane {lane} has no effort-to-model map; it runs its own model at {effort}"
        model = ""
    else:
        entries = sorted(settings.models.items(), key=lambda item: rank(item[0]))
        at_or_below = [item for item in entries if rank(item[0]) <= rank(effort)]
        source, model = at_or_below[-1] if at_or_below else entries[0]
        if source == effort:
            reason = f"lane {lane} maps {effort} to {model}"
        elif at_or_below:
            reason = f"lane {lane} maps {effort} to {model} (its {source} entry)"
        else:
            reason = f"lane {lane} has no entry at or below {effort}; uses its lowest entry {source}: {model}"
        premium = by_tier_premium or model in premium_set
    if premium:
        reason += f"; premium, needs {settings.approval}"
    return ModelChoice(lane, effort, model, premium, settings.approval if premium else None, reason)


def fallback_check(
    effort: str,
    fallback_lanes: Sequence[str],
    maps: Mapping[str, LaneEffort],
    approvals_present: Collection[str],
    *,
    premium_models: Collection[str] = (),
    now: datetime | None = None,
) -> list[str]:
    """Problems with running ``effort`` on every lane in ``fallback_lanes`` (pass the first
    lane too: the check is the same for every hop). A tier must be valid on the worst lane:
    a tier above a lane's cap or not accepted by it would be lowered there, and a tier that
    becomes a premium model needs that lane's approval file in ``approvals_present`` (file
    names in the task folder). Empty when the job may run on every lane as stated."""
    if effort not in EFFORTS:
        return [f"unknown effort {effort!r}; expected one of {', '.join(EFFORTS)}"]
    present = set(approvals_present)
    problems: list[str] = []
    for lane in dict.fromkeys(fallback_lanes):
        settings = maps.get(lane) or LaneEffort(name=lane)
        clamped = clamp(effort, settings, now)
        if clamped.effort != effort:
            problems.append(
                f"effort {effort} is not valid on fallback lane {lane} ({'; '.join(clamped.reasons)}); "
                f"choose a tier every lane runs as stated, or remove {lane} from the fallbacks"
            )
            continue
        choice = resolve_model(lane, effort, maps, premium_models)
        if choice.premium and choice.approval_file_needed not in present:
            what = f"premium model {choice.model}" if choice.model else "a premium tier"
            problems.append(
                f"effort {effort} becomes {what} on fallback lane {lane}; add {choice.approval_file_needed} "
                f"to the task folder, lower the effort, or remove {lane} from the fallbacks"
            )
    return problems


# -- parsing -------------------------------------------------------------------


def _tier_map(table: Mapping[str, Any], key: str, problems: list[str]) -> dict[str, str]:
    raw = table.get(key, {})
    if not isinstance(raw, Mapping):
        problems.append(f"[effort.{key}] must be a table of name = tier")
        return {}
    result = {}
    for name, value in raw.items():
        if value not in EFFORTS:
            problems.append(f"[effort.{key}] {name} must be one of {', '.join(EFFORTS)} (got {value!r})")
        else:
            result[name] = value
    return result


def _keywords(raw: Any, problems: list[str]) -> tuple[KeywordRule, ...]:
    if not isinstance(raw, list):
        problems.append("[[effort.keywords]] must be a list of tables")
        return ()
    rules = []
    for index, item in enumerate(raw, 1):
        where = f"[[effort.keywords]] #{index}"
        if not isinstance(item, Mapping):
            problems.append(f"{where} must be a table")
            continue
        before = len(problems)
        problems.extend(f"{where} unknown key {key!r}" for key in item if key not in {"pattern", "tier"})
        pattern, value = item.get("pattern"), item.get("tier")
        if not isinstance(pattern, str) or not pattern:
            problems.append(f"{where} pattern must be a non-empty regular expression")
        else:
            try:
                re.compile(pattern)
            except re.error as exc:
                problems.append(f"{where} pattern {pattern!r} is not a valid regular expression: {exc}")
        if value not in EFFORTS:
            problems.append(f"{where} tier must be one of {', '.join(EFFORTS)} (got {value!r})")
        if len(problems) == before:
            rules.append(KeywordRule(pattern, value))
    return tuple(rules)


def _sizes(raw: Any, problems: list[str]) -> tuple[SizeRule, ...]:
    if not isinstance(raw, list):
        problems.append("[[effort.size]] must be a list of tables")
        return ()
    rules = []
    for index, item in enumerate(raw, 1):
        where = f"[[effort.size]] #{index}"
        if not isinstance(item, Mapping):
            problems.append(f"{where} must be a table")
            continue
        before = len(problems)
        problems.extend(f"{where} unknown key {key!r}" for key in item if key not in {"min_chars", "max_chars", "tier"})
        bounds = [key for key in ("min_chars", "max_chars") if key in item]
        if len(bounds) != 1:
            problems.append(f"{where} needs exactly one of min_chars or max_chars")
        for key in bounds:
            if not _is_int(item[key]) or item[key] < 0:
                problems.append(f"{where} {key} must be a whole number of 0 or more")
        if item.get("tier") not in EFFORTS:
            problems.append(f"{where} tier must be one of {', '.join(EFFORTS)} (got {item.get('tier')!r})")
        if len(problems) == before:
            rules.append(SizeRule(tier=item["tier"], min_chars=item.get("min_chars"), max_chars=item.get("max_chars")))
    return tuple(rules)


def _lane(name: str, raw: Any, premium: tuple[str, ...], problems: list[str]) -> LaneEffort | None:
    where = f"[effort.lanes.{name}]"
    if not isinstance(raw, Mapping):
        problems.append(f"{where} must be a table")
        return None
    before = len(problems)
    known = {"efforts", "max_effort", "max_effort_until", "models", "premium_models", "premium_from", "approval_file"}
    problems.extend(f"{where} unknown key {key!r}" for key in raw if key not in known)
    efforts = raw.get("efforts", list(EFFORTS))
    if not isinstance(efforts, list) or not efforts or not all(item in EFFORTS for item in efforts):
        problems.append(f"{where} efforts must be a non-empty list of tiers from {', '.join(EFFORTS)}")
        efforts = list(EFFORTS)
    efforts_sorted = tuple(sorted(set(efforts), key=rank))
    max_effort = raw.get("max_effort")
    if max_effort is not None and max_effort not in EFFORTS:
        problems.append(f"{where} max_effort must be one of {', '.join(EFFORTS)} (got {max_effort!r})")
    elif max_effort is not None and rank(max_effort) < rank(efforts_sorted[0]):
        problems.append(f"{where} max_effort {max_effort!r} is below every tier the lane accepts "
                        f"({', '.join(efforts_sorted)}); lower efforts or raise the cap")
    until = None
    if "max_effort_until" in raw:
        until = _aware(raw["max_effort_until"])
        if until is None:
            problems.append(f"{where} max_effort_until must be a date-time with a UTC offset, e.g. 2027-01-05T00:00:00+00:00")
        if max_effort is None:
            problems.append(f"{where} max_effort_until needs max_effort")
    models = raw.get("models", {})
    if not isinstance(models, Mapping):
        problems.append(f"{where} models must be a table of tier = model")
        models = {}
    for tier_name, model in models.items():
        if tier_name not in EFFORTS:
            problems.append(f"{where} models: unknown tier {tier_name!r}")
        if not isinstance(model, str) or not model.strip():
            problems.append(f"{where} models.{tier_name} must be a model name")
    lane_premium = _names(raw, "premium_models", where, problems)
    premium_from = raw.get("premium_from")
    if premium_from is not None and premium_from not in EFFORTS:
        problems.append(f"{where} premium_from must be one of {', '.join(EFFORTS)} (got {premium_from!r})")
    approval = raw.get("approval_file", "")
    if not isinstance(approval, str) or any(sep in approval for sep in "/\\"):
        problems.append(f"{where} approval_file must be a plain file name")
    if len(problems) > before:
        return None
    return LaneEffort(
        name=name,
        efforts=efforts_sorted,
        max_effort=max_effort,
        max_effort_until=until,
        models=MappingProxyType({key: value.strip() for key, value in models.items()}),
        premium_models=tuple(dict.fromkeys([*premium, *lane_premium])),
        premium_from=premium_from,
        approval_file=approval.strip(),
    )


def _names(table: Mapping[str, Any], key: str, where: str, problems: list[str]) -> tuple[str, ...]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        problems.append(f"{where} {key} must be a list of names")
        return ()
    return tuple(item.strip() for item in value)


def _aware(value: Any) -> datetime | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(timezone.utc)
    return None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)

