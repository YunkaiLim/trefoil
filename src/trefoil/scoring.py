"""Scores and points for each lane and model generation (REQUIREMENTS "v1.2 owner
requirements" 3, CREW.md section 3).

Nothing here is a fixed formula with fixed answers. A score exists only where production
left evidence, and every number is relative to what this crew actually did:

- **Evidence.** One line of ``.trefoil/score-events.jsonl`` per observation: who (lane, model),
  which dimension, a value from 0 to 1, a weight, where it came from and *why*. The governor
  adds evidence when a governed task ends; the owner adds ratings; feedback verdicts and
  version verdicts are read from their own ledgers at scoring time.
- **Recency.** Evidence loses half its weight every ``half_life_days``: a model is scored on
  what it does now.
- **The crew's own baseline.** A subject's score on a dimension is pulled toward the crew's
  measured average on that dimension, strongly with little evidence and hardly at all with
  much (``prior_strength``). No baseline is written into the code.
- **Token cost is relative.** Tokens are compared with the median of the same kind of task in
  this project, never with an absolute number.
- **No data, no score.** Below ``min_samples`` a dimension shows as "not enough data"; the
  overall score uses only dimensions with enough, each weighted by the owner's weight and by
  how much evidence stands behind it.
- **Dimensions are data.** The defaults follow the owner's list; a new name in the evidence or
  in ``[scoring.dimensions]`` is a new dimension.

Points are the running total: each observation earns or costs points by how far it lies from
the crew's average on its dimension. Scores say how good a subject is now; points say how
much it has contributed. Scores are shown, not obeyed: nothing here changes routing."""

from __future__ import annotations

import json
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from trefoil import ledger
from trefoil.config import Config, ConfigError, load_extension_table
from trefoil.timeutil import from_iso, to_iso

EVENTS_FILE = "score-events.jsonl"
USAGE_FILE = "USAGE.json"  # in a task folder: the tokens the run's own CLI reported
OWNER = "owner"
# The owner's list (requirement 3), plus what the other records measure. Labels are shown as given.
DEFAULT_DIMENSIONS: dict[str, str] = {
    "correctness": "Correctness",
    "token_conversion": "Token conversion",
    "token_cost": "Token cost",
    "goal_drift": "Staying on the goal",
    "honesty": "Honesty",
    "backend": "Backend",
    "frontend": "Frontend",
    "commanding": "Commanding accuracy",
    "requirements": "Requirements work",
    "creativity": "Creativity",
    "companionship": "Companionship",
    "acceptance": "Owner's acceptance",
    "review_accuracy": "Review accuracy",
}
DEFAULT_CATEGORIES: dict[str, tuple[str, ...]] = {
    "backend": ("backend", "api", "server", "database"),
    "frontend": ("frontend", "ui", "web", "css"),
    "requirements": ("requirements", "spec", "docs"),
    "creativity": ("creative", "design", "writing"),
}
DEFAULT_SEATS: dict[str, str] = {"commander": "commanding"}
# Ends that say nothing about the quality of the model's work: its quota, a lock, a cancel, a rule.
NOT_THE_WORK = frozenset({"quota", "lock-timeout", "transient", "cancelled", "limit", "content-filter", "declined",
                          "punted"})
_KEYS = {"half_life_days", "prior_strength", "min_samples", "owner_weight", "dimensions", "categories", "seats"}


class ScoreError(ValueError):
    def __init__(self, problems: Sequence[str] | str):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class ScoreSettings:
    """``[scoring]`` in ``trefoil.toml``."""

    half_life_days: float = 30.0
    prior_strength: float = 4.0  # how much evidence it takes to move halfway from the crew average
    min_samples: int = 3  # observations before a dimension is shown as a score
    owner_weight: float = 3.0  # an owner's rating counts as this many observations
    labels: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_DIMENSIONS))
    weights: Mapping[str, float] = field(default_factory=dict)  # dimension -> weight in the overall score (default 1)
    categories: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: dict(DEFAULT_CATEGORIES))
    seats: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_SEATS))

    def weight(self, dimension: str) -> float:
        return float(self.weights.get(dimension, 1.0))

    def label(self, dimension: str) -> str:
        return self.labels.get(dimension) or dimension.replace("_", " ").capitalize()

    def dimension_for(self, category: str = "", seat: str = "", tags: Iterable[str] = ()) -> str:
        """The skill dimension a task counts toward: by its seat, else by its category or tags."""
        if seat and seat in self.seats:
            return self.seats[seat]
        names = [item.strip().lower() for item in (category, *tags) if item and item.strip()]
        for dimension, words in self.categories.items():
            if any(name == dimension or name in words for name in names):
                return dimension
        return ""


def settings_from_table(table: Mapping[str, Any]) -> ScoreSettings:
    problems = [f"[scoring] unknown key: {key}" for key in sorted(set(table) - _KEYS)]
    values: dict[str, Any] = {}
    for key, low, high in (("half_life_days", 0.5, 3650), ("prior_strength", 0, 1000), ("owner_weight", 0.1, 100)):
        value = table.get(key, getattr(ScoreSettings, key))
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            problems.append(f"[scoring] {key} must be a number from {low} to {high}")
            continue
        values[key] = float(value)
    samples = table.get("min_samples", ScoreSettings.min_samples)
    if isinstance(samples, bool) or not isinstance(samples, int) or not 1 <= samples <= 1000:
        problems.append("[scoring] min_samples must be a whole number from 1 to 1000")
        samples = ScoreSettings.min_samples
    labels, weights = dict(DEFAULT_DIMENSIONS), {}
    dimensions = table.get("dimensions", {})
    if not isinstance(dimensions, Mapping):
        problems.append("[scoring.dimensions] must be a table: NAME = { label = \"...\", weight = 1.0 }")
        dimensions = {}
    for name, entry in dimensions.items():
        if isinstance(entry, (int, float)) and not isinstance(entry, bool):
            entry = {"weight": entry}
        if not isinstance(entry, Mapping) or set(entry) - {"label", "weight"}:
            problems.append(f"[scoring.dimensions] {name}: use label and weight")
            continue
        weight = entry.get("weight", 1.0)
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not 0 <= weight <= 100:
            problems.append(f"[scoring.dimensions] {name}: weight must be a number from 0 to 100")
            continue
        weights[str(name)] = float(weight)
        if isinstance(entry.get("label"), str) and entry["label"].strip():
            labels[str(name)] = entry["label"].strip()
        else:
            labels.setdefault(str(name), str(name).replace("_", " ").capitalize())
    categories = {key: tuple(words) for key, words in DEFAULT_CATEGORIES.items()}
    given = table.get("categories", {})
    if not isinstance(given, Mapping):
        problems.append("[scoring.categories] must be a table: DIMENSION = [\"category\", ...]")
        given = {}
    for name, words in given.items():
        if not isinstance(words, list) or not all(isinstance(word, str) and word.strip() for word in words):
            problems.append(f"[scoring.categories] {name}: a list of category names")
            continue
        categories[str(name)] = tuple(word.strip().lower() for word in words)
    seats = dict(DEFAULT_SEATS)
    given = table.get("seats", {})
    if not isinstance(given, Mapping) or not all(isinstance(value, str) and value.strip() for value in given.values()):
        problems.append("[scoring.seats] must be a table: SEAT = \"dimension\"")
        given = {}
    seats.update({str(key): str(value).strip() for key, value in given.items()})
    if problems:
        raise ConfigError(problems)
    return ScoreSettings(min_samples=samples, labels=labels, weights=weights, categories=categories, seats=seats, **values)


def load_settings(config: Config) -> ScoreSettings:
    return settings_from_table(load_extension_table(config.root, "scoring"))


# -- evidence ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Evidence:
    at: datetime
    lane: str
    dimension: str
    value: float  # 0 (worst) to 1 (best)
    weight: float = 1.0
    model: str = ""
    source: str = ""  # governor | owner | feedback | versions | usage | entropy | a lane's name
    why: str = ""
    task: str = ""
    category: str = ""

    @property
    def subject(self) -> str:
        return f"{self.lane}/{self.model}" if self.model else self.lane

    def to_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {"event": "evidence", "at": to_iso(self.at), "lane": self.lane,
                               "dimension": self.dimension, "value": round(self.value, 4), "weight": round(self.weight, 4)}
        for key in ("model", "source", "why", "task", "category"):
            if getattr(self, key):
                row[key] = getattr(self, key)
        return row


@dataclass(frozen=True)
class Usage:
    """The tokens one task used, as the run's own CLI reported them."""

    at: datetime
    lane: str
    tokens: int
    model: str = ""
    task: str = ""
    category: str = ""
    good: bool | None = None  # whether the work was kept (finished, accepted); None when not known

    def to_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {"event": "usage", "at": to_iso(self.at), "lane": self.lane, "tokens": self.tokens}
        for key in ("model", "task", "category"):
            if getattr(self, key):
                row[key] = getattr(self, key)
        if self.good is not None:
            row["good"] = self.good
        return row


def record(state_dir: Path, *, at: datetime, lane: str, dimension: str, value: float, why: str, weight: float = 1.0,
           model: str = "", source: str = "", task: str = "", category: str = "") -> Evidence:
    """Add one observation. ``why`` is required: a score nobody can explain does not motivate."""
    problems = []
    lane, dimension = ledger.text(lane, 80), ledger.text(dimension, 60).lower().replace(" ", "_")
    if not lane:
        problems.append("evidence needs the lane it is about")
    if not dimension:
        problems.append("evidence needs a dimension")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        problems.append("a value is a number from 0 to 1")
    if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not 0 < weight <= 100:
        problems.append("a weight is a number above 0, at most 100")
    if not ledger.text(why):
        problems.append("evidence needs a reason (why)")
    if problems:
        raise ScoreError(problems)
    made = Evidence(at, lane, dimension, float(value), float(weight), ledger.text(model, 120), ledger.text(source, 40),
                    ledger.text(why, 300), ledger.text(task, 120), ledger.text(category, 60).lower())
    ledger.append(Path(state_dir) / EVENTS_FILE, made.to_dict())
    return made


def record_usage(state_dir: Path, *, at: datetime, lane: str, tokens: int, model: str = "", task: str = "",
                 category: str = "", good: bool | None = None) -> Usage:
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens <= 0:
        raise ScoreError("tokens is a whole number above 0")
    if not ledger.text(lane):
        raise ScoreError("usage needs the lane it is about")
    made = Usage(at, ledger.text(lane, 80), tokens, ledger.text(model, 120), ledger.text(task, 120),
                 ledger.text(category, 60).lower(), good)
    ledger.append(Path(state_dir) / EVENTS_FILE, made.to_dict())
    return made


def load(state_dir: Path) -> tuple[list[Evidence], list[Usage], int]:
    rows, bad = ledger.read(Path(state_dir) / EVENTS_FILE)
    evidence, usages = [], []
    for row in rows:
        try:
            at, lane = from_iso(row["at"]), row["lane"]
            if not isinstance(lane, str) or not lane:
                raise ValueError("lane")
            model, task, category = (_s(row, key) for key in ("model", "task", "category"))
            if row.get("event") == "usage":
                tokens, good = row["tokens"], row.get("good")
                if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens <= 0 or not isinstance(good, bool | None):
                    raise ValueError("usage")
                usages.append(Usage(at, lane, tokens, model, task, category, good))
            elif row.get("event") == "evidence":
                value, weight = row["value"], row.get("weight", 1.0)
                if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in (value, weight)) \
                        or not 0 <= value <= 1 or weight <= 0 or not isinstance(row.get("dimension"), str):
                    raise ValueError("evidence")
                evidence.append(Evidence(at, lane, row["dimension"], float(value), float(weight), model,
                                         _s(row, "source"), _s(row, "why"), task, category))
            else:
                raise ValueError("event")
        except (KeyError, TypeError, ValueError):
            bad += 1
    return evidence, usages, bad


def usage_from_folder(folder: Path) -> tuple[int, str] | None:
    """``(tokens, model)`` from a task folder's ``USAGE.json``: ``{"tokens": N}`` or
    ``{"tokens_in": N, "tokens_out": N}``, with an optional ``"model"``. Trefoil reads only
    this file, which the run's own wrapper writes from the CLI's documented output."""
    try:
        data = json.loads((Path(folder) / USAGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    parts = [data.get(key) for key in ("tokens",) if key in data] or [data.get("tokens_in"), data.get("tokens_out")]
    if not parts or any(isinstance(item, bool) or not isinstance(item, int) or item < 0 for item in parts):
        return None
    total = sum(parts)
    model = data.get("model") if isinstance(data.get("model"), str) else ""
    return (total, ledger.text(model, 120)) if total > 0 else None


def usage_evidence(usages: Sequence[Usage]) -> list[Evidence]:
    """What the token counts say, relative to this project's own tasks of the same kind.

    ``token_cost``: ``1 / (1 + tokens / median)``, so the median task scores 0.5, half the
    tokens 0.67 and double 0.33. ``token_conversion``: 1 when the work was kept and 0 when it
    was not, weighted by the tokens spent, so an expensive failure costs more than a cheap
    one. With fewer than two usages there is nothing to compare and no evidence."""
    if len(usages) < 2:
        return []
    overall = statistics.median(item.tokens for item in usages)
    by_category: dict[str, list[int]] = {}
    for item in usages:
        by_category.setdefault(item.category, []).append(item.tokens)
    out = []
    for item in usages:
        same = by_category[item.category]
        median = statistics.median(same) if item.category and len(same) >= 3 else overall
        ratio = item.tokens / median if median else 1.0
        versus = f"the median {item.category} task" if item.category and len(same) >= 3 else "the median task"
        common = {"model": item.model, "source": "usage", "task": item.task, "category": item.category}
        out.append(Evidence(item.at, item.lane, "token_cost", 1 / (1 + ratio), 1.0,
                            why=f"{item.tokens} tokens, {ratio:.2f}x {versus}", **common))
        if item.good is not None:
            out.append(Evidence(item.at, item.lane, "token_conversion", 1.0 if item.good else 0.0, min(4.0, max(0.25, ratio)),
                                why=f"{item.tokens} tokens went into work that was {'kept' if item.good else 'not kept'}",
                                **common))
    return out


# -- the scores --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DimensionScore:
    dimension: str
    score: float  # 0..100, pulled toward the crew average by how little evidence there is
    raw: float  # 0..100, the subject's own weighted average
    samples: int
    evidence: float  # the decayed weight behind it
    confidence: float  # 0..1
    enough: bool  # whether there are min_samples observations
    crew: float  # 0..100, the crew average it is compared with

    def to_dict(self) -> dict[str, Any]:
        return {"dimension": self.dimension, "score": round(self.score, 1), "raw": round(self.raw, 1),
                "samples": self.samples, "confidence": round(self.confidence, 2), "enough": self.enough,
                "crew": round(self.crew, 1)}


@dataclass(frozen=True)
class SubjectScore:
    subject: str
    lane: str
    model: str
    overall: float | None  # 0..100; None until some dimension has enough data
    points: int
    dimensions: tuple[DimensionScore, ...]
    samples: int

    def dimension(self, name: str) -> DimensionScore | None:
        return next((item for item in self.dimensions if item.dimension == name), None)

    def to_dict(self) -> dict[str, Any]:
        return {"subject": self.subject, "lane": self.lane, "model": self.model,
                "overall": round(self.overall, 1) if self.overall is not None else None, "points": self.points,
                "samples": self.samples, "dimensions": [item.to_dict() for item in self.dimensions]}


@dataclass(frozen=True)
class ScoreBoard:
    at: datetime
    subjects: tuple[SubjectScore, ...] = ()  # best overall first; those without a score last
    unreadable: int = 0

    def get(self, subject: str) -> SubjectScore | None:
        return next((item for item in self.subjects if item.subject == subject), None)

    def to_dict(self) -> dict[str, Any]:
        return {"at": to_iso(self.at), "subjects": [item.to_dict() for item in self.subjects],
                "unreadable": self.unreadable}


def compute(evidence: Sequence[Evidence], now: datetime, settings: ScoreSettings | None = None, *,
            unreadable: int = 0) -> ScoreBoard:
    """Scores and points from evidence. Pure: the caller gathers the evidence."""
    settings = settings or ScoreSettings()
    k = settings.prior_strength
    sums: dict[tuple[str, str], list[float]] = {}  # (subject, dimension) -> [decayed weight, weighted value, count]
    crew: dict[str, list[float]] = {}  # dimension -> [decayed weight, weighted value]
    plain: dict[str, list[float]] = {}  # dimension -> [weight, weighted value], not decayed (the points baseline)
    who: dict[str, tuple[str, str]] = {}
    for item in evidence:
        age_days = max(0.0, (now - item.at).total_seconds() / 86400)
        weight = item.weight * 0.5 ** (age_days / settings.half_life_days)
        cell = sums.setdefault((item.subject, item.dimension), [0.0, 0.0, 0])
        cell[0] += weight
        cell[1] += weight * item.value
        cell[2] += 1
        both = crew.setdefault(item.dimension, [0.0, 0.0])
        both[0] += weight
        both[1] += weight * item.value
        flat = plain.setdefault(item.dimension, [0.0, 0.0])
        flat[0] += item.weight
        flat[1] += item.weight * item.value
        who[item.subject] = (item.lane, item.model)
    judged = {dimension: len({subject for subject, name in sums if name == dimension}) for dimension in crew}
    points: dict[str, float] = {}
    for item in evidence:
        # Against the crew's all-time average; a dimension only one subject has evidence on is
        # compared with the midpoint, or everything it did would cancel out.
        flat = plain[item.dimension]
        baseline = flat[1] / flat[0] if judged[item.dimension] > 1 and flat[0] else 0.5
        points[item.subject] = points.get(item.subject, 0.0) + item.weight * (item.value - baseline) * 10
    subjects = []
    for subject, (lane, model) in who.items():
        found = []
        for (name, dimension), (weight, total, count) in sums.items():
            if name != subject or weight <= 0:
                continue
            mean = crew[dimension][1] / crew[dimension][0] if crew[dimension][0] else 0.5
            found.append(DimensionScore(
                dimension, 100 * (total + k * mean) / (weight + k), 100 * total / weight, int(count), weight,
                weight / (weight + k) if weight + k else 1.0, count >= settings.min_samples, 100 * mean))
        found.sort(key=lambda entry: (-settings.weight(entry.dimension), entry.dimension))
        usable = [(settings.weight(entry.dimension) * entry.confidence, entry.score) for entry in found if entry.enough]
        total_weight = sum(weight for weight, _ in usable)
        overall = sum(weight * score for weight, score in usable) / total_weight if total_weight > 0 else None
        subjects.append(SubjectScore(subject, lane, model, overall, round(points.get(subject, 0.0)), tuple(found),
                                     sum(entry.samples for entry in found)))
    subjects.sort(key=lambda entry: (entry.overall is None, -(entry.overall or 0.0), -entry.points, entry.subject))
    return ScoreBoard(now, tuple(subjects), unreadable)


def render_text(board: ScoreBoard, settings: ScoreSettings | None = None) -> str:
    settings = settings or ScoreSettings()
    if not board.subjects:
        return "No evidence yet. Scores appear once governed tasks finish, feedback is judged or the owner rates work."
    lines = []
    for entry in board.subjects:
        overall = f"{entry.overall:.0f}/100" if entry.overall is not None else "not enough data"
        lines.append(f"{entry.subject}: {overall}, {entry.points:+d} points, {entry.samples} observation(s)")
        for item in entry.dimensions:
            shown = f"{item.score:.0f}" if item.enough else "not enough data"
            lines.append(f"    {settings.label(item.dimension)}: {shown} ({item.samples} observed, own average "
                         f"{item.raw:.0f}, crew {item.crew:.0f})")
    if board.unreadable:
        lines.append(f"({board.unreadable} line(s) of {EVENTS_FILE} could not be read)")
    return "\n".join(lines)


def render_html_section(board: ScoreBoard, settings: ScoreSettings | None = None) -> str:
    """The scores as a section of the channel page (every value escaped)."""
    import html

    settings = settings or ScoreSettings()
    e = html.escape
    out = ["<h2>Scores</h2>"]
    if not board.subjects:
        out.append('<p class="muted">No evidence yet.</p>')
    for entry in board.subjects:
        overall = f"{entry.overall:.0f}/100" if entry.overall is not None else "not enough data"
        out.append(f'<section class="lane"><div class="head"><b>{e(entry.subject)}</b>'
                   f'<span class="state">{e(overall)}</span></div>'
                   f'<p class="muted">{entry.points:+d} points from {entry.samples} observation(s).</p>')
        shown = [item for item in entry.dimensions if item.enough]
        if shown:
            out.append("<p>" + ", ".join(f"{e(settings.label(item.dimension))} {item.score:.0f}" for item in shown) + "</p>")
        out.append("</section>")
    return "\n".join(out)


def _s(row: Mapping[str, Any], key: str) -> str:
    value = row.get(key)
    return value if isinstance(value, str) else ""
