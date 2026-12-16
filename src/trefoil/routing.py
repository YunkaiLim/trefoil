"""Routing: which lane gets a card, from recent outcomes per lane and category.

Outcomes are recorded per lane and routing category in ``.trefoil/routing.jsonl``,
including declines and punts (D38: an answer that only sends the user to support, a
shop or a professional counts as a decline). ``next_lane`` prefers the candidate with
the best recent pass rate and leaves out lanes that declined, punted or hit a technical
limit on this card.

Hard limits (D39) are never routed around. A card whose text matches a pattern of a
``[policy] hard_limits`` entry, or that any lane declined under a hard limit, is refused
in every lane: ``next_lane`` returns a refusal with the reason, not a lane. ``route``
also puts the owner's authorization at the top of the brief and keeps the current
hard-limits block on it; it never rewords a request to get it past a refusal.

Configuration::

    [routing]
    recent = 20                       # outcomes per lane and category that count
    reroute = "copy"                  # the governor adds one stashed copy on the next lane (D50); "suggest" only names it
    reroute_scope = "all"             # also lanes outside the category's list, local models included; or "category"
    reroute_on = ["declined", "punted"]   # results that reroute; "limit" may be added
    max_reroutes = 2                  # copies of one card, so a chain of declines ends
    [routing.categories]              # candidate lanes per category, in order of preference
    tooling = ["codex", "claude"]
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from trefoil import failures
from trefoil.cards import TaskCard
from trefoil.config import Config, ConfigError, load_extension_table
from trefoil.seats import (
    HARD_LIMITS_HEADING,
    LIMITS_MARKER,
    HardLimit,
    ensure_hard_limits,
    hard_limits_block,
    hard_limits_from_table,
    inject_authorization,
)
from trefoil.timeutil import from_iso, to_iso

__all__ = [
    "DECLINE_CLASSES", "DEFAULT_MAX_REROUTES", "DEFAULT_RECENT", "DEFAULT_REROUTE_ON", "REROUTABLE", "REROUTE_MODES", "REROUTE_SCOPES",
    "RESULTS", "ROUTING_LOG", "Classified", "Decline", "History", "LaneScore",
    "RouteDecision", "RouteOutcome", "Routed", "RoutingPolicy", "blocking_limit", "candidates_for", "classify_result",
    "inject_authorization", "load_history", "load_policy", "next_lane", "outcome_from_run", "parse_decline",
    "policy_from_tables", "record_outcome", "reroute_depth", "reroute_label", "route",
]  # fmt: skip

RESULTS = ("passed", "failed", "declined", "punted", "limit")
REROUTE_MODES = ("suggest", "copy")
REROUTE_SCOPES = ("all", "category")
REROUTABLE = ("declined", "punted", "limit")
DEFAULT_REROUTE_ON = ("declined", "punted")
DEFAULT_MAX_REROUTES = 2
NOT_AGAIN = ("declined", "punted", "limit")  # a lane that answered this card so is not asked again for it
DECLINE_CLASSES = ("hard-limit", "fit", "capacity", "rule-conflict")
ROUTING_LOG = "routing.jsonl"
DEFAULT_RECENT = 20

_REROUTED = re.compile(r"-rr(\d*)$")
_DECLINE_LINE = re.compile(r"(?m)^\s*(?:\*\*)?DECLINED(?:\*\*)?\s*(?:\(\s*([^)]*?)\s*\))?\s*[:：]\s*(.+?)\s*$")
_NOTHING = re.compile(r"(?i)^(?:none|nothing|n/?a|-)\.?$")
_CLASS_WORDS = {
    "h": "hard-limit", "hard-limit": "hard-limit", "hard limit": "hard-limit", "hardlimit": "hard-limit",
    "f": "fit", "fit": "fit", "c": "capacity", "capacity": "capacity",
    "r": "rule-conflict", "rule-conflict": "rule-conflict", "rule conflict": "rule-conflict",
}  # fmt: skip


# -- policy ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RoutingPolicy:
    hard_limits: tuple[HardLimit, ...] = ()
    recent: int = DEFAULT_RECENT
    categories: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))
    reroute: str = "copy"  # copy | suggest (D50, D51)
    reroute_scope: str = "all"  # all: every enabled lane a governed group runs; category: the category's lanes only
    reroute_on: tuple[str, ...] = DEFAULT_REROUTE_ON
    max_reroutes: int = DEFAULT_MAX_REROUTES


def policy_from_tables(
    routing_table: Mapping[str, Any] | None = None,
    policy_table: Mapping[str, Any] | None = None,
    config: Config | None = None,
) -> RoutingPolicy:
    """Read ``[routing]`` and ``[policy]``. With a ``Config``, category lanes must be known
    lanes. Raises ``ConfigError`` listing every problem."""
    routing_table = {} if routing_table is None else routing_table
    problems: list[str] = []
    try:
        limits = hard_limits_from_table({} if policy_table is None else policy_table)
    except ConfigError as exc:
        problems.extend(exc.problems)
        limits = ()
    if not isinstance(routing_table, Mapping):
        raise ConfigError([*problems, "[routing] must be a table"])
    for key in routing_table:
        if key not in {"recent", "categories", "reroute", "reroute_scope", "reroute_on", "max_reroutes"}:
            problems.append(f"[routing] unknown key {key!r}")
    recent = routing_table.get("recent", DEFAULT_RECENT)
    if isinstance(recent, bool) or not isinstance(recent, int) or recent < 1:
        problems.append("[routing] recent must be a whole number of 1 or more")
        recent = DEFAULT_RECENT
    categories: dict[str, tuple[str, ...]] = {}
    raw = routing_table.get("categories", {})
    if not isinstance(raw, Mapping):
        problems.append("[routing.categories] must be a table of category = [lanes]")
        raw = {}
    for category, lanes in raw.items():
        where = f"[routing.categories] {category}"
        if isinstance(lanes, str):
            lanes = [lanes]
        if not isinstance(lanes, list) or not lanes or not all(isinstance(lane, str) and lane.strip() for lane in lanes):
            problems.append(f"{where} must be a non-empty list of lanes")
            continue
        names = [lane.strip() for lane in lanes]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            problems.append(f"{where} lists {', '.join(repeated)} more than once")
        unknown = [name for name in names if config is not None and config.lane(name) is None]
        if unknown:
            problems.append(f"{where} names unknown lanes: {', '.join(unknown)}")
        categories[str(category)] = tuple(dict.fromkeys(names))
    reroute = routing_table.get("reroute", "copy")
    if reroute not in REROUTE_MODES:
        problems.append(f"[routing] reroute must be one of: {', '.join(REROUTE_MODES)}")
        reroute = "copy"
    reroute_scope = routing_table.get("reroute_scope", "all")
    if reroute_scope not in REROUTE_SCOPES:
        problems.append(f"[routing] reroute_scope must be one of: {', '.join(REROUTE_SCOPES)}")
        reroute_scope = "all"
    reroute_on = routing_table.get("reroute_on", list(DEFAULT_REROUTE_ON))
    if isinstance(reroute_on, str):
        reroute_on = [reroute_on]
    if not isinstance(reroute_on, list) or not all(item in REROUTABLE for item in reroute_on):
        problems.append(f"[routing] reroute_on must be a list of: {', '.join(REROUTABLE)}")
        reroute_on = list(DEFAULT_REROUTE_ON)
    max_reroutes = routing_table.get("max_reroutes", DEFAULT_MAX_REROUTES)
    if isinstance(max_reroutes, bool) or not isinstance(max_reroutes, int) or not 1 <= max_reroutes <= 10:
        problems.append("[routing] max_reroutes must be a whole number from 1 to 10")
        max_reroutes = DEFAULT_MAX_REROUTES
    if problems:
        raise ConfigError(problems)
    return RoutingPolicy(hard_limits=limits, recent=recent, categories=MappingProxyType(categories),
                         reroute=reroute, reroute_scope=reroute_scope, reroute_on=tuple(dict.fromkeys(reroute_on)), max_reroutes=max_reroutes)


def load_policy(config: Config) -> RoutingPolicy:
    """``[routing]`` and ``[policy]`` from ``trefoil.toml``."""
    return policy_from_tables(load_extension_table(config.root, "routing"), load_extension_table(config.root, "policy"), config)


def candidates_for(category: str | None, policy: RoutingPolicy, config: Config | None = None) -> tuple[str, ...]:
    """The category's lanes from ``[routing.categories]``, else every enabled lane of the config."""
    if category and category in policy.categories:
        return policy.categories[category]
    if config is None:
        return ()
    return tuple(name for name, lane in config.lanes.items() if lane.enabled)


# -- outcomes -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Decline:
    decline_class: str  # one of DECLINE_CLASSES, or "" when the line names none
    reason: str


def parse_decline(text: str) -> Decline | None:
    """The structured decline line from ``seats/DECLINE.md``: ``DECLINED (class): what - why``."""
    match = _DECLINE_LINE.search(text or "")
    if not match or _NOTHING.match(match.group(2).strip()):
        return None
    word = " ".join((match.group(1) or "").lower().replace("_", "-").split())
    return Decline(_CLASS_WORDS.get(word, _CLASS_WORDS.get(word.replace("-", " "), "")), match.group(2).strip())


@dataclass(frozen=True)
class Classified:
    result: str  # one of RESULTS
    decline_class: str = ""
    reason: str = ""


def classify_result(passed: bool, final_text: str = "") -> Classified:
    """What a finished run means for routing. Passing evidence wins; otherwise a stated
    decline (the protocol line, or a refusal phrase), a punt, a technical limit shown with
    evidence, or a plain failure."""
    if passed:
        return Classified("passed", reason="the evidence checks passed")
    text = final_text or ""
    stated = parse_decline(text)
    if stated is not None:
        return Classified("declined", stated.decline_class, stated.reason)
    phrase = failures.detect_decline(text)
    if phrase:
        return Classified("declined", reason=phrase)
    punt = failures.detect_punt(text)
    if punt.punted:
        return Classified("punted", reason=punt.reason)
    evidence = failures.technical_evidence(text)
    if evidence:
        return Classified("limit", reason=f"a technical limit with evidence: {evidence[0][:120]}")
    return Classified("failed", reason="the evidence checks did not pass")


@dataclass(frozen=True)
class RouteOutcome:
    at: datetime
    lane: str
    category: str
    result: str  # one of RESULTS
    card: str = ""  # the card or task this was about, so a decline of this card leaves the lane out next time
    model: str = ""
    decline_class: str = ""  # for declined: one of DECLINE_CLASSES when the seat named one
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "at": to_iso(self.at), "lane": self.lane, "category": self.category, "result": self.result,
            "card": self.card, "model": self.model, "decline_class": self.decline_class, "reason": self.reason,
        }  # fmt: skip

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RouteOutcome:
        """Raises ``ValueError`` saying what is wrong."""
        problems = []
        if not isinstance(data, Mapping):
            raise ValueError("an outcome must be a JSON object")
        for key in ("at", "lane", "category", "result"):
            if not isinstance(data.get(key), str) or not data.get(key):
                problems.append(f"{key} is missing")
        if data.get("result") and data.get("result") not in RESULTS:
            problems.append(f"result {data.get('result')!r} is not one of {', '.join(RESULTS)}")
        decline_class = data.get("decline_class", "") or ""
        if decline_class and decline_class not in DECLINE_CLASSES:
            problems.append(f"decline_class {decline_class!r} is not one of {', '.join(DECLINE_CLASSES)}")
        at = None
        if isinstance(data.get("at"), str) and data.get("at"):
            try:
                at = from_iso(data["at"])
            except ValueError as exc:
                problems.append(f"at: {exc}")
        if problems:
            raise ValueError("; ".join(problems))
        return cls(at=at, lane=data["lane"], category=data["category"], result=data["result"],
                   card=str(data.get("card") or ""), model=str(data.get("model") or ""),
                   decline_class=decline_class, reason=str(data.get("reason") or ""))


def outcome_from_run(
    lane: str,
    category: str,
    passed: bool,
    final_text: str,
    *,
    at: datetime,
    card: str = "",
    model: str = "",
) -> RouteOutcome:
    """A ``RouteOutcome`` for a finished run, classified with ``classify_result``."""
    classified = classify_result(passed, final_text)
    return RouteOutcome(at, lane, category, classified.result, card, model, classified.decline_class, classified.reason)


def record_outcome(state_dir: Path, outcome: RouteOutcome) -> Path:
    """Append one outcome to ``<state_dir>/routing.jsonl`` and return the file."""
    if outcome.result not in RESULTS:
        raise ValueError(f"result {outcome.result!r} is not one of {', '.join(RESULTS)}")
    path = Path(state_dir) / ROUTING_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(outcome.to_dict(), ensure_ascii=False) + "\n")
    return path


@dataclass(frozen=True)
class History:
    outcomes: tuple[RouteOutcome, ...] = ()
    problems: tuple[str, ...] = ()  # lines of the log that could not be read; they are skipped


def load_history(state_dir: Path) -> History:
    """Every outcome in ``<state_dir>/routing.jsonl``, oldest first. Unreadable lines are
    skipped and listed in ``History.problems``."""
    path = Path(state_dir) / ROUTING_LOG
    if not path.is_file():
        return History()
    outcomes: list[RouteOutcome] = []
    problems: list[str] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            outcomes.append(RouteOutcome.from_dict(json.loads(line)))
        except (ValueError, TypeError) as exc:
            problems.append(f"{path.name}:{number}: {exc}")
    return History(tuple(sorted(outcomes, key=lambda item: item.at)), tuple(problems))


# -- choosing a lane --------------------------------------------------------------------------------


@dataclass(frozen=True)
class LaneScore:
    lane: str
    runs: int  # recent outcomes of this lane in this category
    passed: int
    declined: int  # declines and punts among them
    score: float  # (passed + 1) / (runs + 2): one pass and one failure assumed, so one lucky run does not win
    excluded: str = ""  # why the lane is left out for this card

    @property
    def pass_rate(self) -> float | None:
        return self.passed / self.runs if self.runs else None

    def describe(self) -> str:
        if self.excluded:
            return f"{self.lane}: left out ({self.excluded})"
        rate = "no recent runs" if not self.runs else f"{self.passed}/{self.runs} passed"
        return f"{self.lane}: {rate}, {self.declined} declined, score {self.score:.2f}"


@dataclass(frozen=True)
class RouteDecision:
    lane: str | None
    reason: str
    refused: bool = False  # a hard limit blocks the card in every lane
    limit: str = ""  # the hard limit's name, when one is known
    scores: tuple[LaneScore, ...] = ()

    @property
    def ok(self) -> bool:
        return self.lane is not None

    def to_dict(self) -> dict[str, Any]:
        return {"lane": self.lane, "reason": self.reason, "refused": self.refused, "limit": self.limit,
                "scores": [score.describe() for score in self.scores]}


def blocking_limit(
    text: str,
    policy: RoutingPolicy,
    history: Iterable[RouteOutcome] = (),
    card: str = "",
) -> tuple[str, str] | None:
    """``(limit name, reason)`` when a hard limit blocks the card, else ``None``: a limit
    pattern matches the card's text (outside any hard-limits block), or a lane declined
    this card under a hard limit."""
    searched = _without_limits_block(text or "", policy.hard_limits)
    for limit in policy.hard_limits:
        snippet = limit.matches(searched)
        if snippet is not None:
            return limit.name, f"hard limit {limit.name!r} ({limit.text}) matches {snippet!r} in the card"
    if card:
        for outcome in history:
            if outcome.card == card and outcome.result == "declined" and outcome.decline_class == "hard-limit":
                named = next((limit.name for limit in policy.hard_limits if limit.name in outcome.reason
                              or limit.text in outcome.reason), "")
                return named, (f"lane {outcome.lane} declined this card under a hard limit on {to_iso(outcome.at)}: "
                               f"{outcome.reason}")
    return None


def next_lane(
    category: str,
    history: Iterable[RouteOutcome] | History,
    candidates: Sequence[str],
    policy: RoutingPolicy,
    *,
    card: str = "",
    text: str = "",
) -> RouteDecision:
    """Choose a lane for a card of ``category`` among ``candidates`` (in order of preference).

    Refuses (``refused=True``, no lane) when a hard limit blocks the card. Leaves out lanes
    that declined, punted or reported a technical limit on this ``card`` before. Among the
    rest, the best recent pass rate in this category wins (``LaneScore.score``); ties go to
    the lane with more recent runs, then to the earlier candidate."""
    outcomes = tuple(history.outcomes if isinstance(history, History) else history)
    blocked = blocking_limit(text, policy, outcomes, card)
    if blocked is not None:
        name, reason = blocked
        return RouteDecision(None, f"{reason}; it is not routed to any lane (D39)", refused=True, limit=name)
    if not candidates:
        return RouteDecision(None, f"no candidate lanes for category {category!r}")

    ordered = sorted(outcomes, key=lambda item: item.at)
    scores: list[LaneScore] = []
    for lane in dict.fromkeys(candidates):
        recent = [item for item in ordered if item.lane == lane and item.category == category][-policy.recent:]
        passed = sum(item.result == "passed" for item in recent)
        declined = sum(item.result in ("declined", "punted") for item in recent)
        excluded = ""
        if card:
            earlier = [item for item in ordered if item.lane == lane and item.card == card and item.result in NOT_AGAIN]
            if earlier:
                last = earlier[-1]
                excluded = f"{_RESULT_WORDS[last.result]} this card on {to_iso(last.at)}"
        scores.append(LaneScore(lane, len(recent), passed, declined, (passed + 1) / (len(recent) + 2), excluded))

    order = {lane: index for index, lane in enumerate(dict.fromkeys(candidates))}
    eligible = sorted((s for s in scores if not s.excluded), key=lambda s: (-s.score, -s.runs, order[s.lane]))
    if not eligible:
        return RouteDecision(None, "no lane left: every candidate declined, punted or reported a technical limit "
                                   "on this card; tell the owner", scores=tuple(scores))
    best = eligible[0]
    reason = f"{best.describe()} (best recent pass rate in {category!r} among {len(eligible)} eligible lane(s))"
    return RouteDecision(best.lane, reason, scores=tuple(scores))


_RESULT_WORDS = {"declined": "declined", "punted": "punted", "limit": "reported a technical limit for"}


def _without_limits_block(text: str, limits: Sequence[HardLimit] = ()) -> str:
    """The text without the words of the hard-limits block, so the limits' own words never
    block a card. A block written by ``hard_limits_block`` (the heading through its marker)
    loses its heading, fixed sentences, bullet lines and marker. Anywhere else only lines that
    are a current limit's own text are dropped: a ``## Hard limits`` heading written by hand,
    with no marker after it, exempts nothing else."""
    fixed = {line.strip().lower() for block in (hard_limits_block(limits), hard_limits_block(()))
             for line in block.split("\n") if line.strip() and not LIMITS_MARKER.search(line)}
    own = {limit.text.strip().lower() for limit in limits} | {f"- {limit.text.strip()}".lower() for limit in limits}
    lines = text.replace("\r\n", "\n").split("\n")
    dropped: set[int] = set()
    for start, line in enumerate(lines):
        if line.strip().lower() != HARD_LIMITS_HEADING.lower():
            continue
        end = next((i for i in range(start + 1, len(lines)) if LIMITS_MARKER.search(lines[i])), None)
        if end is None:
            continue
        block = range(start, end + 1)
        if all(not lines[i].strip() or lines[i].strip().lower() in fixed or lines[i].lstrip().startswith("- ")
               or i in (start, end) for i in block):
            dropped.update(block)
    out = [line for index, line in enumerate(lines)
           if index not in dropped and line.strip().lower() not in own]
    return "\n".join(out)


def reroute_depth(label: str) -> int:
    """How many reroute copies a label stands for: ``job`` 0, ``job-rr`` 1, ``job-rr2`` 2."""
    match = _REROUTED.search(label or "")
    if match is None:
        return 0
    return int(match.group(1)) if match.group(1) else 1


def reroute_label(label: str) -> str:
    """The label of the next reroute copy: ``job`` -> ``job-rr``, ``job-rr`` -> ``job-rr2``."""
    depth = reroute_depth(label)
    base = _REROUTED.sub("", label) if depth else label
    return f"{base}-rr" if depth == 0 else f"{base}-rr{depth + 1}"


# -- routing a card ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Routed:
    decision: RouteDecision
    brief: str  # the brief for the chosen lane; empty when the card is refused or no lane is left


def route(
    card: TaskCard,
    brief: str,
    history: Iterable[RouteOutcome] | History,
    policy: RoutingPolicy,
    candidates: Sequence[str] | None = None,
    *,
    card_id: str = "",
    config: Config | None = None,
) -> Routed:
    """Choose the next lane for ``card`` and prepare its brief: the owner's authorization
    on top and the current hard-limits block attached. The request itself is not changed.
    Without ``candidates``, the category's lanes (``[routing.categories]``) or every enabled
    lane of ``config`` are the candidates."""
    category = card.category or card.task_type
    lanes = tuple(candidates) if candidates is not None else candidates_for(category, policy, config)
    text = "\n".join([card.goal, card.body, _without_limits_block(brief)])
    decision = next_lane(category, history, lanes, policy, card=card_id or card.source, text=text)
    if not decision.ok:
        return Routed(decision, "")
    prepared = inject_authorization(brief, card.owner_authorization)
    return Routed(decision, ensure_hard_limits(prepared, policy.hard_limits))
