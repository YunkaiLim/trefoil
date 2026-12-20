"""Guards: repeated failures turned into code-enforced rules, each with its own tests.

A guard looks at one task before it starts: the brief, the task folder, the task's
profile, a snapshot of the machine and the queue, recent history and the records
kept in the task folder. It answers with one action:

- ``refuse``: do not accept the task (at submit);
- ``hold``: do not start it yet (at admission);
- ``warn``: start it, but say so;
- ``require:<file>``: hold it until an approval file of that name is in the task folder.

Built-in guards are Python (``BUILTIN_GUARDS``). Project guards are declarative TOML
(``[[guards.rules]]`` in ``trefoil.toml``). Every guard carries pass and fail examples,
and a declarative rule without them does not load (D36). ``test_examples`` runs them.

``evaluate`` is pure: it reads a ``GuardContext`` and touches nothing else. The
wording of every guard is generic; projects add their own through rules.
"""

from __future__ import annotations

import fnmatch
import math
import posixpath
import re
import shutil
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any

from trefoil.cards import EFFORTS, RESOURCE_KINDS, parse_resource
from trefoil.config import CONFIG_FILE, STATE_DIR, Config, ConfigError, load_extension_table
from trefoil.gate import glob_to_regex

ACTIONS = ("refuse", "hold", "warn")  # plus "require:<file>"
REQUIRE = "require:"
VERDICTS = ("refuse", "require", "hold", "warn", "pass")  # strongest first
MATCHERS = (
    "brief_regex", "brief_missing", "folder_regex", "files_missing", "files_present",
    "lane_in", "effort_in", "resources_in", "history_count",
)  # fmt: skip
CONTEXT_KEYS = ("brief", "folder", "files", "profile", "snapshot", "history", "records", "settings", "now")
HISTORY_KEYS = ("kind", "at", "minutes_ago", "hours_ago", "goal", "folder", "lane", "effort", "task_type", "state")
EXAMPLE_NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)  # "now" of an example that names none
BUILTIN_SOURCE = "built-in"
PROPOSALS_DIR = "proposals"

# Approval files the built-in guards ask for. The owner puts them in the task folder.
APPROVAL_FILES = MappingProxyType({
    "rework-round-budget": "ROUND_OK.txt",
    "restart-same-goal": "RESTART_OK.txt",
    "premium-model-needs-approval": "PREMIUM_OK.txt",
    "failover-to-costlier-lane": "FAILOVER_OK.txt",
    "public-action-needs-approval": "PUBLIC_OK.txt",
})  # fmt: skip

DEFAULT_CITATION = (
    r"(?i)\bD\d{1,4}\b|\bdecision\s*(?:#|:|id\b)|\bdecisions?\.md\b|\bowner (?:rule|decision)s?\b"
    r"|\bper (?:the )?owner\b|\b(?:source|ref)\s*:|决定|决策|拍板"
)

_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class GuardError(ValueError):
    """Raised with every problem found in guard settings, rules or examples."""

    def __init__(self, problems: Iterable[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


# -- settings --------------------------------------------------------------------------


@dataclass(frozen=True)
class GuardSettings:
    """Parameters of the built-in guards: the plain keys of ``[guards]``.

    They travel inside the ``GuardContext`` so a guard reads only its context, and so
    examples can state the settings they need."""

    effort_streak: int = 5  # this many releases (or submissions) in a row at one effort ...
    effort_streak_minutes: float = 30.0  # ... inside this many minutes need a stated reason
    effort_streak_at: str = "release"  # release: the governor's own releases | submit: submissions | off
    round_budget: int = 2  # rework rounds above this need ROUND_OK.txt
    restart_limit: int = 2  # this many cancelled runs of one goal ...
    restart_window_hours: float = 24.0  # ... inside this window need RESTART_OK.txt
    premium_efforts: tuple[str, ...] = ("max", "ultra", "persistent")
    premium_models: tuple[str, ...] = ()  # glob patterns of model names that need PREMIUM_OK.txt
    lane_costs: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))  # lane -> cost weight
    disk_free_mb_min: float = 0.0  # 0 = the disk-floor guard is off
    min_evidence_px: int = 1280  # long edge of an evidence image below this is a thumbnail
    leniency_threshold: float = 0.3  # reviewer score minus verifier score at or above this is flagged
    deny_assets: tuple[str, ...] = ()  # owner deny list: glob patterns of asset names, case-insensitive
    public_task_types: tuple[str, ...] = ("publish", "deploy", "release")
    citation_pattern: str = DEFAULT_CITATION  # what counts as citing a decision

    @classmethod
    def from_table(cls, table: Mapping[str, Any], base: GuardSettings | None = None) -> GuardSettings:
        """Read the settings keys of ``[guards]`` (``rules`` and ``disabled`` are skipped)."""
        problems: list[str] = []
        settings = _settings_from({k: v for k, v in table.items() if k not in _TABLE_KEYS}, "[guards]", problems, base)
        if problems:
            raise GuardError(problems)
        return settings


_TABLE_KEYS = {"rules", "disabled"}
_INT_SETTINGS = {"effort_streak": 2, "round_budget": 1, "restart_limit": 1, "min_evidence_px": 1}
_POSITIVE_SETTINGS = {"effort_streak_minutes", "restart_window_hours", "leniency_threshold"}
_LIST_SETTINGS = {"premium_efforts", "premium_models", "deny_assets", "public_task_types"}
# where the effort streak is counted: the governor's own releases in a lane, submissions (the
# owner's submit tool enforces it, so the governor skips it), or nowhere
STREAK_AT = ("release", "submit", "off")
SAME_EFFORT_FILE = "SAME_EFFORT_OK.txt"  # in a task folder: the same effort again is intended


def _settings_from(raw: Any, where: str, problems: list[str], base: GuardSettings | None = None) -> GuardSettings:
    base = base or GuardSettings()
    if not isinstance(raw, Mapping):
        problems.append(f"{where} must be a table")
        return base
    known = {f.name for f in fields(GuardSettings)}
    values: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in known:
            problems.append(f"{where} unknown key {key!r}")
        elif key in _INT_SETTINGS:
            if not _is_int(value) or value < _INT_SETTINGS[key]:
                problems.append(f"{where} {key} must be a whole number of {_INT_SETTINGS[key]} or more")
            else:
                values[key] = value
        elif key in _POSITIVE_SETTINGS:
            if not _is_number(value) or not math.isfinite(value) or value <= 0:
                problems.append(f"{where} {key} must be a positive number")
            else:
                values[key] = float(value)
        elif key == "disk_free_mb_min":
            if not _is_number(value) or not math.isfinite(value) or value < 0:
                problems.append(f"{where} {key} must be a number of 0 or more")
            else:
                values[key] = float(value)
        elif key in _LIST_SETTINGS:
            items = [value] if isinstance(value, str) else value
            if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
                problems.append(f"{where} {key} must be a list of non-empty strings")
            elif key == "premium_efforts" and any(item.strip() not in EFFORTS for item in items):
                problems.append(f"{where} premium_efforts must name efforts from: {', '.join(EFFORTS)}")
            else:
                values[key] = tuple(item.strip() for item in items)
        elif key == "lane_costs":
            if not isinstance(value, Mapping) or not all(
                _is_number(cost) and math.isfinite(cost) and cost > 0 for cost in value.values()
            ):
                problems.append(f"{where} lane_costs must map lane names to positive numbers")
            else:
                values[key] = MappingProxyType({str(lane): float(cost) for lane, cost in value.items()})
        elif key == "effort_streak_at":
            if value not in STREAK_AT:
                problems.append(f"{where} {key} must be one of: {', '.join(repr(item) for item in STREAK_AT)}")
            else:
                values[key] = value
        elif key == "citation_pattern":
            if not isinstance(value, str) or not value.strip():
                problems.append(f"{where} {key} must be a regular expression")
            elif _compile(value, f"{where} {key}", problems) is not None:
                values[key] = value
    return _replace(base, values)


def _replace(settings: GuardSettings, values: Mapping[str, Any]) -> GuardSettings:
    current = {f.name: getattr(settings, f.name) for f in fields(GuardSettings)}
    current.update(values)
    return GuardSettings(**current)


# -- context ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HistoryEvent:
    """One recent event of a task: a submission, a start, a cancel or an outcome."""

    kind: str  # submit | start | cancel | outcome (or any word a recorder uses)
    at: datetime
    goal: str = ""
    folder: str = ""
    lane: str = ""
    effort: str = ""
    task_type: str = ""
    state: str = ""  # for outcomes: done, needs-work, failed, declined, punted, ...


@dataclass(frozen=True)
class GuardContext:
    """Everything a guard may look at. Guards read nothing else.

    ``profile`` describes the task (lane, seat, effort, goal, model, allowed writes ...),
    ``snapshot`` the machine and the queue (running tasks, free disk, lane script hashes),
    ``records`` structured files from the task folder (a review record, an asset manifest).
    The keys each built-in guard reads are listed in ``docs/GUARDS.md``."""

    now: datetime
    brief: str = ""  # the card or brief text, goal included
    folder: str = ""  # the task folder, as a path or a name
    files: tuple[str, ...] = ()  # the task folder listing, relative paths with "/"
    profile: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    snapshot: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    history: tuple[HistoryEvent, ...] = ()
    records: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    settings: GuardSettings = GuardSettings()

    @property
    def lane(self) -> str:
        return _text(self.profile.get("lane"))

    @property
    def effort(self) -> str:
        return _text(self.profile.get("effort"))

    @property
    def goal(self) -> str:
        return _text(self.profile.get("goal"))

    def matching_files(self, pattern: str) -> list[str]:
        """Entries of the folder listing that match a glob (``*`` stays in one directory,
        ``**`` crosses them), ignoring case."""
        regex = glob_to_regex(_slashes(pattern).casefold())
        return [name for name in self.files if regex.fullmatch(name.casefold())]

    def has_file(self, pattern: str) -> bool:
        return bool(self.matching_files(pattern))


def context_from_dict(data: Mapping[str, Any], now: datetime | None = None, base: GuardSettings | None = None) -> GuardContext:
    """Build a context from a plain mapping, the form examples are written in.

    Keys: ``brief``, ``folder``, ``files``, ``profile``, ``snapshot``, ``history``,
    ``records``, ``settings`` and ``now``. History events take ``at`` (an aware time)
    or ``minutes_ago`` / ``hours_ago``. Raises ``GuardError`` listing every problem."""
    problems: list[str] = []
    context = _context_from(data, "context", problems, now, base)
    if problems:
        raise GuardError(problems)
    return context


def _context_from(data: Any, where: str, problems: list[str], now: datetime | None, base: GuardSettings | None) -> GuardContext:
    if not isinstance(data, Mapping):
        problems.append(f"{where} must be a table")
        return GuardContext(now=now or EXAMPLE_NOW)
    for key in data:
        if key not in CONTEXT_KEYS:
            problems.append(f"{where} unknown key {key!r} (keys: {', '.join(CONTEXT_KEYS)})")
    moment = now or EXAMPLE_NOW
    if "now" in data:
        parsed = _aware(data["now"])
        if parsed is None:
            problems.append(f"{where} now must be a date-time with a UTC offset")
        else:
            moment = parsed
    texts = {}
    for key in ("brief", "folder"):
        value = data.get(key, "")
        if not isinstance(value, str):
            problems.append(f"{where} {key} must be text")
            value = ""
        texts[key] = value
    files = data.get("files", [])
    if not isinstance(files, list) or not all(isinstance(item, str) and item.strip() for item in files):
        problems.append(f"{where} files must be a list of file names")
        files = []
    tables = {}
    for key in ("profile", "snapshot", "records"):
        value = data.get(key, {})
        if not isinstance(value, Mapping):
            problems.append(f"{where} {key} must be a table")
            value = {}
        tables[key] = MappingProxyType(dict(value))
    history: list[HistoryEvent] = []
    raw_history = data.get("history", [])
    if not isinstance(raw_history, list):
        problems.append(f"{where} history must be a list of tables")
        raw_history = []
    for index, item in enumerate(raw_history, start=1):
        event = _event_from(item, f"{where} history[{index}]", problems, moment)
        if event is not None:
            history.append(event)
    settings = _settings_from(data.get("settings", {}), f"{where} settings", problems, base)
    return GuardContext(
        now=moment,
        brief=texts["brief"],
        folder=_slashes(texts["folder"]),
        files=tuple(_slashes(item) for item in files),
        profile=tables["profile"],
        snapshot=tables["snapshot"],
        history=tuple(history),
        records=tables["records"],
        settings=settings,
    )


def _event_from(item: Any, where: str, problems: list[str], now: datetime) -> HistoryEvent | None:
    if not isinstance(item, Mapping):
        problems.append(f"{where} must be a table")
        return None
    before = len(problems)
    for key in item:
        if key not in HISTORY_KEYS:
            problems.append(f"{where} unknown key {key!r} (keys: {', '.join(HISTORY_KEYS)})")
    times = [key for key in ("at", "minutes_ago", "hours_ago") if key in item]
    at = now
    if len(times) > 1:
        problems.append(f"{where} give one of at, minutes_ago or hours_ago")
    elif times == ["at"]:
        parsed = _aware(item["at"])
        if parsed is None:
            problems.append(f"{where} at must be a date-time with a UTC offset")
        else:
            at = parsed
    elif times:
        value = item[times[0]]
        if not _is_number(value) or not math.isfinite(value) or value < 0:
            problems.append(f"{where} {times[0]} must be a number of 0 or more")
        else:
            at = now - (timedelta(minutes=value) if times[0] == "minutes_ago" else timedelta(hours=value))
    texts = {}
    for key in ("kind", "goal", "folder", "lane", "effort", "task_type", "state"):
        value = item.get(key, "submit" if key == "kind" else "")
        if not isinstance(value, str):
            problems.append(f"{where} {key} must be text")
            value = ""
        texts[key] = value.strip()
    if len(problems) > before:
        return None
    return HistoryEvent(at=at, **texts)


# -- guards, hits and examples ---------------------------------------------------------


@dataclass(frozen=True)
class Examples:
    """Minimal context mappings (see ``context_from_dict``) the guard must pass and fail."""

    passing: tuple[Mapping[str, Any], ...] = ()
    failing: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class Guard:
    """A named rule. ``detect`` returns the evidence when the rule fires, else ``None``."""

    name: str
    incident: str  # the failure this guard exists for, in generic words
    applies: Callable[[GuardContext], bool]
    detect: Callable[[GuardContext], str | None]
    action: str  # refuse | hold | warn | require:<file>
    reason: str  # what a hit tells the person reading it
    examples: Examples
    checks: str = ""  # what ``detect`` looks at, in words (for listings and GUARDS.md)
    source: str = BUILTIN_SOURCE  # "built-in", or the file a rule came from

    @property
    def required_file(self) -> str | None:
        return self.action[len(REQUIRE):] if self.action.startswith(REQUIRE) else None

    @property
    def blocks(self) -> bool:
        return self.action != "warn"


@dataclass(frozen=True)
class GuardHit:
    guard: str
    action: str
    reason: str
    evidence: str
    incident: str = ""
    satisfied: bool = False  # a require:<file> hit whose file is in the task folder

    @property
    def required_file(self) -> str | None:
        return self.action[len(REQUIRE):] if self.action.startswith(REQUIRE) else None

    @property
    def effect(self) -> str:
        """refuse, require, hold, warn, or pass for a satisfied requirement."""
        if self.satisfied:
            return "pass"
        return "require" if self.required_file else self.action

    @property
    def blocking(self) -> bool:
        return self.effect in ("refuse", "require", "hold")

    def describe(self) -> str:
        if self.satisfied:
            return f"{self.guard}: approved by {self.required_file} ({self.evidence})"
        verb = f"needs {self.required_file} in the task folder" if self.required_file else self.action
        return f"{self.guard} [{verb}]: {self.reason} ({self.evidence})"

    def to_dict(self) -> dict[str, Any]:
        return {
            "guard": self.guard, "action": self.action, "effect": self.effect, "reason": self.reason,
            "evidence": self.evidence, "incident": self.incident, "satisfied": self.satisfied,
        }  # fmt: skip


@dataclass(frozen=True)
class ExampleResult:
    guard: str
    expected: str  # "pass" or "fail"
    index: int  # 1-based position in examples.pass or examples.fail
    ok: bool
    detail: str


def evaluate(ctx: GuardContext, guards: Iterable[Guard]) -> list[GuardHit]:
    """Every hit, in guard order. A ``require:<file>`` hit whose file is in the task folder
    is kept with ``satisfied=True`` so the decision log can show the approval. A guard that
    raises becomes a hit of its own (``hold`` for blocking guards, ``warn`` otherwise), so a
    broken guard is never silently skipped."""
    hits: list[GuardHit] = []
    for guard in guards:
        try:
            evidence = guard.detect(ctx) if guard.applies(ctx) else None
        except Exception as exc:  # noqa: BLE001 - reported as a hit, never swallowed
            hits.append(GuardHit(guard.name, "hold" if guard.blocks else "warn", f"guard {guard.name} could not run",
                                 f"{type(exc).__name__}: {exc}", guard.incident))
            continue
        if evidence is None:
            continue
        required = guard.required_file
        hits.append(GuardHit(guard.name, guard.action, guard.reason, evidence, guard.incident,
                             satisfied=bool(required) and ctx.has_file(required)))
    return hits


def verdict(hits: Iterable[GuardHit]) -> str:
    """The strongest effect among the hits: refuse, require, hold, warn or pass."""
    effects = {hit.effect for hit in hits}
    return next((name for name in VERDICTS if name in effects), "pass")


def test_examples(guards: Iterable[Guard]) -> list[ExampleResult]:
    """Run every guard's own examples. A pass example must give no unsatisfied hit from
    that guard; a fail example must give one. Examples start from the default settings."""
    results: list[ExampleResult] = []
    for guard in guards:
        for expected, cases in (("pass", guard.examples.passing), ("fail", guard.examples.failing)):
            for index, case in enumerate(cases, start=1):
                results.append(_run_example(guard, expected, index, case))
    return results


test_examples.__test__ = False  # not a pytest test, despite the name


def _run_example(guard: Guard, expected: str, index: int, case: Mapping[str, Any]) -> ExampleResult:
    try:
        ctx = context_from_dict(case)
    except GuardError as exc:
        return ExampleResult(guard.name, expected, index, False, f"bad example: {exc}")
    hits = [hit for hit in evaluate(ctx, [guard]) if not hit.satisfied]
    if expected == "pass":
        ok = not hits
        detail = "no hit" if ok else f"unexpected hit: {hits[0].describe()}"
    else:
        ok = bool(hits)
        detail = hits[0].describe() if ok else "the guard did not fire"
    return ExampleResult(guard.name, expected, index, ok, detail)


def render_hits(hits: Sequence[GuardHit]) -> str:
    if not hits:
        return "No guard fired."
    return "\n".join(f"- {hit.describe()}" for hit in hits) + f"\nVerdict: {verdict(hits)}"


def render_results(results: Sequence[ExampleResult]) -> str:
    failed = [result for result in results if not result.ok]
    lines = [f"FAIL {r.guard} examples.{r.expected}[{r.index}]: {r.detail}" for r in failed]
    guards = len({result.guard for result in results})
    lines.append(f"{len(results) - len(failed)}/{len(results)} examples behaved as stated across {guards} guard(s).")
    return "\n".join(lines)


# -- registry and loading --------------------------------------------------------------


@dataclass(frozen=True)
class GuardSet:
    """The guards in force for a project and the settings their contexts carry."""

    guards: tuple[Guard, ...]
    settings: GuardSettings = GuardSettings()

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(guard.name for guard in self.guards)

    def get(self, name: str) -> Guard | None:
        return next((guard for guard in self.guards if guard.name == name), None)

    def context(self, now: datetime, **values: Any) -> GuardContext:
        """A context that carries these settings."""
        return GuardContext(now=now, settings=self.settings, **values)

    def evaluate(self, ctx: GuardContext) -> list[GuardHit]:
        return evaluate(ctx, self.guards)


def builtin_guards() -> tuple[Guard, ...]:
    return BUILTIN_GUARDS


def load_guards(root: Path, config: Config | None = None) -> GuardSet:
    """Built-in guards (minus ``[guards] disabled``) plus the ``[[guards.rules]]`` of
    ``trefoil.toml``. With a config, ``lane_costs`` default to the lanes' ``cost_weight``
    and ``disk_free_mb_min`` to the hardware threshold of the same name. The effort streak
    reads ``[effort] streak_limit`` and ``streak_window_minutes`` when ``[guards]`` does not
    set ``effort_streak`` and ``effort_streak_minutes`` (one rule, one value)."""
    try:
        table = load_extension_table(Path(root), "guards")
        effort_table = load_extension_table(Path(root), "effort")
    except ConfigError as exc:
        raise GuardError(exc.problems) from exc
    return guard_set_from_table(table, config=config, source=CONFIG_FILE, effort_table=effort_table)


# [effort] key -> the [guards] key of the same rule (the effort-streak guard)
STREAK_KEYS = MappingProxyType({"streak_limit": "effort_streak", "streak_window_minutes": "effort_streak_minutes"})


def guard_set_from_table(
    table: Mapping[str, Any],
    config: Config | None = None,
    source: str = CONFIG_FILE,
    effort_table: Mapping[str, Any] | None = None,
) -> GuardSet:
    problems: list[str] = []
    base = GuardSettings()
    if config is not None:
        base = _replace(base, {
            "lane_costs": MappingProxyType({name: lane.cost_weight for name, lane in config.lanes.items()}),
            "disk_free_mb_min": config.thresholds.disk_free_mb_min,
        })  # fmt: skip
    base = _streak_base(base, table, effort_table or {}, problems)
    settings = _settings_from({k: v for k, v in table.items() if k not in _TABLE_KEYS}, "[guards]", problems, base)
    disabled = table.get("disabled", [])
    builtin_names = {guard.name for guard in BUILTIN_GUARDS}
    if not isinstance(disabled, list) or not all(isinstance(name, str) for name in disabled):
        problems.append("[guards] disabled must be a list of built-in guard names")
        disabled = []
    for name in disabled:
        if name not in builtin_names:
            problems.append(f"[guards] disabled names an unknown built-in guard {name!r}")
    rules: tuple[Guard, ...] = ()
    try:
        rules = parse_rules(table.get("rules", []), source=source, reserved=builtin_names)
    except GuardError as exc:
        problems.extend(exc.problems)
    if problems:
        raise GuardError(problems)
    kept = tuple(guard for guard in BUILTIN_GUARDS if guard.name not in disabled)
    return GuardSet(guards=kept + rules, settings=settings)


def _streak_base(base: GuardSettings, table: Mapping[str, Any], effort_table: Mapping[str, Any],
                 problems: list[str]) -> GuardSettings:
    """The effort-streak values of ``[effort]`` as the default of the ``[guards]`` keys. When
    both tables set the rule with different values, that is a problem: one rule, one value."""
    if not isinstance(effort_table, Mapping):
        return base
    values: dict[str, Any] = {}
    for effort_key, guard_key in STREAK_KEYS.items():
        if effort_key not in effort_table:
            continue
        value = effort_table[effort_key]
        if guard_key in table and table[guard_key] != value:
            problems.append(f"[effort] {effort_key} = {value!r} and [guards] {guard_key} = {table[guard_key]!r} set the "
                            f"same effort-streak rule differently; keep one of them")
        values[guard_key] = value
    if not values:
        return base
    checked = _settings_from(values, "[effort]", [], base)  # [effort] reports its own bad values
    return checked


def load_rules_file(path: Path, reserved: Iterable[str] = ()) -> tuple[Guard, ...]:
    """Rules from a TOML file holding ``[[guards.rules]]`` (a proposal, for example)."""
    path = Path(path)
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (tomllib.TOMLDecodeError, UnicodeError, OSError) as exc:
        raise GuardError([f"{path}: {exc}"]) from exc
    table = data.get("guards", {})
    unknown = [key for key in data if key != "guards"]
    if unknown or not isinstance(table, Mapping) or set(table) - {"rules"}:
        raise GuardError([f"{path}: expected only [[guards.rules]] tables"])
    return parse_rules(table.get("rules", []), source=str(path), reserved=reserved)


def parse_rules(rules: Any, source: str = CONFIG_FILE, reserved: Iterable[str] = ()) -> tuple[Guard, ...]:
    """Declarative rules from ``[[guards.rules]]``. Raises ``GuardError`` listing every
    problem; a rule without ``examples.pass`` and ``examples.fail`` is one (D36)."""
    if not isinstance(rules, list):
        raise GuardError(["[[guards.rules]] must be an array of tables"])
    problems: list[str] = []
    reserved = set(reserved)
    seen: set[str] = set()
    parsed: list[Guard] = []
    for index, raw in enumerate(rules, start=1):
        guard = _rule_from(raw, index, source, problems, reserved | seen)
        if guard is not None:
            seen.add(guard.name)
            parsed.append(guard)
    if problems:
        raise GuardError(problems)
    return tuple(parsed)


_RULE_KEYS = ("name", "incident", "action", "reason", "when", "examples")


def _rule_from(raw: Any, index: int, source: str, problems: list[str], taken: set[str]) -> Guard | None:
    name = raw.get("name") if isinstance(raw, Mapping) else None
    where = f"[[guards.rules]] {name!r}" if isinstance(name, str) and name else f"[[guards.rules]] #{index}"
    if not isinstance(raw, Mapping):
        problems.append(f"{where} must be a table")
        return None
    before = len(problems)
    for key in raw:
        if key not in _RULE_KEYS:
            problems.append(f"{where} unknown key {key!r} (keys: {', '.join(_RULE_KEYS)})")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        problems.append(f"{where} name must be lower-case letters, digits and '-'")
    elif name in taken:
        problems.append(f"{where} name is already used by another guard")
    incident = raw.get("incident")
    if not isinstance(incident, str) or not incident.strip():
        problems.append(f"{where} incident must say which failure the rule exists for")
    action = _check_action(raw.get("action"), where, problems)
    reason = raw.get("reason", "")
    if not isinstance(reason, str):
        problems.append(f"{where} reason must be text")
        reason = ""
    detect, checks = _matchers(raw.get("when"), where, problems)
    examples = _examples_from(raw.get("examples"), where, problems)
    if len(problems) > before:
        return None
    return Guard(
        name=name,
        incident=incident.strip(),
        applies=lambda ctx: True,
        detect=detect,
        action=action,
        reason=reason.strip() or incident.strip(),
        examples=examples,
        checks=checks,
        source=source,
    )


def _check_action(action: Any, where: str, problems: list[str]) -> str:
    if isinstance(action, str) and action in ACTIONS:
        return action
    if isinstance(action, str) and action.startswith(REQUIRE):
        name = action[len(REQUIRE):].strip()
        if _FILE_NAME.fullmatch(name) and ".." not in name:
            return REQUIRE + name
        problems.append(f"{where} action require:<file> needs a plain file name such as require:APPROVED.txt")
        return "hold"
    problems.append(f"{where} action must be one of refuse, hold, warn or require:<file> (got {action!r})")
    return "hold"


def _examples_from(raw: Any, where: str, problems: list[str]) -> Examples:
    if not isinstance(raw, Mapping):
        problems.append(f"{where} needs examples.pass and examples.fail (lists of contexts); a rule without tests does not load")
        return Examples()
    for key in raw:
        if key not in ("pass", "fail"):
            problems.append(f"{where} examples has an unknown key {key!r} (keys: pass, fail)")
    lists: dict[str, tuple[Mapping[str, Any], ...]] = {}
    for key in ("pass", "fail"):
        cases = raw.get(key)
        if not isinstance(cases, list) or not cases:
            problems.append(f"{where} examples.{key} must be a non-empty list of contexts")
            lists[key] = ()
            continue
        for number, case in enumerate(cases, start=1):
            _context_from(case, f"{where} examples.{key}[{number}]", problems, None, None)
        lists[key] = tuple(dict(case) for case in cases if isinstance(case, Mapping))
    return Examples(passing=lists["pass"], failing=lists["fail"])


Check = Callable[[GuardContext], "str | None"]


def _matchers(when: Any, where: str, problems: list[str]) -> tuple[Callable[[GuardContext], str | None], str]:
    """All given matchers must hold for the rule to fire (they are joined by AND)."""
    if not isinstance(when, Mapping) or not when:
        problems.append(f"{where} when must be a table with at least one matcher ({', '.join(MATCHERS)})")
        return (lambda ctx: None), ""
    checks: list[Check] = []
    words: list[str] = []
    for key, value in when.items():
        label = f"{where} when.{key}"
        if key not in MATCHERS:
            problems.append(f"{where} when has an unknown matcher {key!r} (matchers: {', '.join(MATCHERS)})")
            continue
        if key in ("brief_regex", "brief_missing", "folder_regex"):
            regex = _compile(value, label, problems) if isinstance(value, str) and value else None
            if not isinstance(value, str) or not value:
                problems.append(f"{label} must be a regular expression")
            if regex is not None:
                checks.append(_regex_check(key, regex))
                words.append(f"{key} {value!r}")
        elif key in ("files_missing", "files_present"):
            names = _string_list(value, label, problems)
            if names:
                checks.append(_files_check(key, names))
                words.append(f"{key} {', '.join(names)}")
        elif key in ("lane_in", "effort_in"):
            names = _string_list(value, label, problems)
            if key == "effort_in" and any(name not in EFFORTS for name in names):
                problems.append(f"{label} must name efforts from: {', '.join(EFFORTS)}")
            elif names:
                checks.append(_profile_in_check(key[: -len("_in")], names))
                words.append(f"{key} {', '.join(names)}")
        elif key == "resources_in":
            wanted = _resource_patterns(value, label, problems)
            if wanted:
                checks.append(_resources_check(wanted))
                words.append(f"resources_in {', '.join(wanted)}")
        else:
            check = _history_check(value, label, problems)
            if check is not None:
                checks.append(check)
                words.append(f"history_count {dict(value)}")

    def detect(ctx: GuardContext) -> str | None:
        found = []
        for check in checks:
            part = check(ctx)
            if part is None:
                return None
            found.append(part)
        return "; ".join(found) if found else None

    return detect, " AND ".join(words)


def _regex_check(key: str, regex: re.Pattern[str]) -> Check:
    def check(ctx: GuardContext) -> str | None:
        if key == "folder_regex":
            match = regex.search(ctx.folder)
            return f"folder {ctx.folder!r} matches {regex.pattern!r}" if match else None
        match = regex.search(ctx.brief)
        if key == "brief_missing":
            return None if match else f"brief has no match for {regex.pattern!r}"
        return f"brief matches {regex.pattern!r}: {_clip(match.group(0))!r}" if match else None

    return check


def _files_check(key: str, names: list[str]) -> Check:
    def check(ctx: GuardContext) -> str | None:
        if key == "files_missing":
            missing = [name for name in names if not ctx.has_file(name)]
            return f"missing from the task folder: {', '.join(missing)}" if missing else None
        present = [found for name in names for found in ctx.matching_files(name)]
        return f"present in the task folder: {', '.join(present)}" if present else None

    return check


def _profile_in_check(key: str, names: list[str]) -> Check:
    def check(ctx: GuardContext) -> str | None:
        value = _text(ctx.profile.get(key))
        return f"{key} {value} is one of {', '.join(names)}" if value in names else None

    return check


def _resource_patterns(value: Any, label: str, problems: list[str]) -> list[str]:
    items = _string_list(value, label, problems)
    wanted: list[str] = []
    for item in items:
        if item.strip() in RESOURCE_KINDS:
            wanted.append(item.strip())  # a bare kind matches any entry of that kind
            continue
        try:
            kind, name = parse_resource(item)
        except ValueError as exc:
            problems.append(f"{label} {exc}")
            continue
        wanted.append(f"{kind}:{name}")
    return wanted


def _resources_check(wanted: list[str]) -> Check:
    def check(ctx: GuardContext) -> str | None:
        declared = _task_resources(ctx)
        hits = [entry for entry in declared if entry in wanted or entry.split(":", 1)[0] in wanted]
        return f"declares {', '.join(hits)}" if hits else None

    return check


def _task_resources(ctx: GuardContext) -> list[str]:
    raw = ctx.profile.get("resources") or ()
    if isinstance(raw, str):
        raw = [raw]
    entries = []
    for item in raw if isinstance(raw, (list, tuple)) else ():
        try:
            kind, value = parse_resource(item)
        except ValueError:
            continue
        entries.append(f"{kind}:{value}")
    return entries


def _history_check(value: Any, label: str, problems: list[str]) -> Check | None:
    if not isinstance(value, Mapping):
        problems.append(f"{label} must be a table such as {{same_goal_within_minutes = 120, n = 2}}")
        return None
    before = len(problems)
    for key in value:
        if key not in ("same_goal_within_minutes", "n", "kinds"):
            problems.append(f"{label} unknown key {key!r} (keys: same_goal_within_minutes, n, kinds)")
    minutes, count = value.get("same_goal_within_minutes"), value.get("n")
    if not _is_number(minutes) or not math.isfinite(minutes) or minutes <= 0:
        problems.append(f"{label} same_goal_within_minutes must be a positive number")
    if not _is_int(count) or count < 1:
        problems.append(f"{label} n must be a whole number of 1 or more")
    kinds = _string_list(value.get("kinds", []), f"{label} kinds", problems) if "kinds" in value else []
    if len(problems) > before:
        return None

    def check(ctx: GuardContext) -> str | None:
        events = _same_goal(ctx, timedelta(minutes=minutes), kinds)
        if len(events) < count:
            return None
        what = "/".join(kinds) if kinds else "event"
        return f"{len(events)} earlier {what}(s) of the same goal within {minutes:g} min"

    return check


def _string_list(value: Any, label: str, problems: list[str]) -> list[str]:
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not items or not all(isinstance(item, str) and item.strip() for item in items):
        problems.append(f"{label} must be a non-empty string or list of non-empty strings")
        return []
    return [item.strip() for item in items]


# -- proposals -------------------------------------------------------------------------


def proposals_dir(state_dir: Path) -> Path:
    return Path(state_dir) / PROPOSALS_DIR


def list_proposals(state_dir: Path) -> list[Path]:
    """Draft rules waiting in ``.trefoil/proposals/``, oldest name first."""
    folder = proposals_dir(state_dir)
    return sorted(folder.glob("*.toml")) if folder.is_dir() else []


def accept_proposal(root: Path, name: str, state_dir: Path | None = None) -> Path:
    """Move a proposed rule into ``trefoil.toml`` once it loads and its examples behave.

    The rule block is appended to ``trefoil.toml`` (created if missing); if the result
    does not load, the file is restored and ``GuardError`` is raised. The proposal is then
    moved to ``proposals/accepted/``. Returns the path of ``trefoil.toml``."""
    root = Path(root)
    state_dir = Path(state_dir) if state_dir is not None else root / STATE_DIR
    source = proposals_dir(state_dir) / f"{name}.toml"
    if not _NAME.fullmatch(name) or not source.is_file():
        raise GuardError([f"no proposal named {name!r} in {proposals_dir(state_dir)}"])
    current = load_guards(root)
    rules = load_rules_file(source, reserved=current.names)
    failed = [result for result in test_examples(rules) if not result.ok]
    if failed:
        raise GuardError([f"{r.guard} examples.{r.expected}[{r.index}]: {r.detail}" for r in failed])
    target = root / CONFIG_FILE
    original = target.read_bytes() if target.is_file() else None
    text = source.read_text(encoding="utf-8")
    prefix = b"" if not original else (b"\n" if original.endswith(b"\n") else b"\n\n")
    target.write_bytes((original or b"") + prefix + text.encode("utf-8"))
    try:
        load_guards(root)
    except GuardError:
        if original is None:
            target.unlink()
        else:
            target.write_bytes(original)
        raise
    accepted = proposals_dir(state_dir) / "accepted"
    accepted.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(accepted / source.name))
    return target


# -- built-in guards -------------------------------------------------------------------

_TIME_BOX = re.compile(r"(?i)\btime[\s_-]?box(?:ed)?\b|时间盒|时限|限时")
_CLOCK = re.compile(r"(?<![\d:：])(?:[01]?\d|2[0-3])\s*[:：]\s*[0-5]\d(?![\d])")
_AM_PM = re.compile(r"(?i)(?<![\w.])\d{1,2}(?:[:.][0-5]\d)?\s*(?:a\.?m\.?|p\.?m\.?)(?![a-z])")
_DATE = re.compile(r"\b\d{4}-\d{1,2}-\d{1,2}\b")
_RELATIVE_TO_NOW = re.compile(
    r"(?i)\bfrom now\b|\b(?:by|until|before) (?:tonight|tomorrow|midnight|noon|the end of (?:the )?day|eod)\b"
    r"|今晚|明天|明早|凌晨|午夜|\d{1,2}\s*点(?:\s*\d{1,2}\s*分?)?\s*(?:前|之前|以前|结束|停止|整)"
)
_ROUND_IN_NAME = re.compile(r"(?i)(?:^|[^a-z0-9])(?:r|round)[_\-\s]?(\d{1,3})(?=$|[^a-z0-9])")
_ROUND_IN_BRIEF = re.compile(r"(?im)^\s*(?:#+\s*)?(?:rework\s+)?round\s*[:#]?\s*(\d{1,3})\b|第\s*(\d{1,3})\s*轮")
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|(?<=[。！？；])\s*|\n+")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_WRITE_VERB = re.compile(
    r"(?i)\b(?:write|writes|writing|save|saves|saving|create|creates|creating|output|outputs|export|exports|render"
    r"|renders|put|place|install|installs|edit|edits|modify|modifies|update|updates|overwrite|overwrites|replace"
    r"|replaces|delete|deletes|remove|removes|move|moves|copy|copies|generate|generates|produce|produces|append"
    r"|appends|patch|patches|commit|add|adds|adding)\b"
    r"|写入|写到|写回|保存|输出|导出|生成|修改|编辑|删除|覆盖|放到|放入|安装|替换|更新|新建|创建|新增|添加"
)
# a path right after one of these is an input, whatever verb the clause has
_READ_BEFORE = re.compile(
    r"(?i)(?:\bfrom|\bread(?:ing)?|\busing|\buse|\bsee|\bper|\bbased on|\breference|\binput|\bsource|参考|读取|根据|来自|从)"
    r"\s*[:：]?\s*$"
)
# a read cue in a clause: the paths after it are inputs until a write verb follows
_READ_VERB = re.compile(r"(?i)\b(?:read|reads|reading|see|sees|refer to|look at|consult)\b|阅读|读取|参考|参见|查阅|详见")
_HEADING = re.compile(r"^\s*#+\s+(.*?)\s*#*\s*$")
# "Files:", "- **Output**:", "> 证明：" ...: the label of a line
_LINE_LABEL = re.compile(r"^\s*(?:>\s*)?(?:[-*+]\s+|\d+[.)]\s+)?(?:\*\*|__)?\s*([^:：*_`\n]{1,40}?)\s*(?:\*\*|__)?\s*[:：]")
_WRITE_LABEL = re.compile(
    r"(?i)^(?:files?|allowed(?:\s+writes?)?|writes?|write\s+scope|outputs?|deliverables?|proofs?|done[\s-]*when)\b"
    r"|^(?:文件|输出|产出|交付|证明|验收|完成标准|写入)"
)
_READ_LABEL = re.compile(
    r"(?i)^(?:context|read|reads|reading|see(?:\s+also)?|references?|inputs?|sources?|background)\b"
    r"|^(?:参考|背景|输入|阅读|上下文|依据|来源)"
)
_CONDITIONAL = (
    re.compile(r"(?i)\bif\b[^.;\n]{1,160}?(?:,|\bthen\b)\s*(?:\w+\s+){0,2}?(?:instead|skip|fall\s*back|use|switch|stop|don't|do not|just|only|leave|omit|drop|ignore)\b"),
    re.compile(r"(?i)\b(?:skip|omit|drop|leave out|fall back to|instead)\b[^.;\n]{0,120}\b(?:if|when)\b"),
    re.compile(r"(?:如果|若|假如|要是)[^。；\n]{1,80}?(?:就|则|改为|改用|跳过|直接|不用|不必|省略|退而)"),
)
_PUBLIC = (
    re.compile(r"(?i)\b(?:npm\s+publish|cargo\s+publish|docker\s+push|gh\s+release\s+create|twine\s+upload|uv\s+publish|poetry\s+publish)\b"),
    re.compile(r"(?i)\b(?:publish|publishes|publishing|deploy|deploys|deploying)\s+(?:it|this|them|that|the|to|on|a|an|our|your|v?\d)\b"),
    re.compile(r"(?i)\bpost\s+(?:it\s+|this\s+|them\s+)?(?:on|to)\s+(?:social|the\s+forum|the\s+blog|a\s+public)"),
    re.compile(r"(?i)\b(?:upload|submit)\s+(?:it\s+|this\s+)?to\s+(?:the\s+)?(?:app\s+store|play\s+store|store|registry|marketplace)\b"),
    re.compile(r"(?i)\brelease\s+(?:it|the\s+(?:build|app|game|package|site|version)|v?\d+(?:\.\d+)+)\b"),
    re.compile(r"发布|上架|公开发布|部署到(?:生产|线上)|推送到(?:线上|生产)|发帖"),
)
# "go live" / 上线 also mean "switch a feature on" inside a product; they count as public only when the
# clause names a public target. Text quoted with CJK corner brackets is someone's words, not an instruction.
_PUBLIC_AMBIGUOUS = (
    re.compile(r"(?i)\b(?:go|goes|going|went)\s+live\b"),
    re.compile(r"上线"),
)
_PUBLIC_TARGET = re.compile(
    r"(?i)\b(?:site|website|store|app\s+store|play\s+store|steam|production|prod|server|public|registry|marketplace|domain)\b"
    r"|网站|官网|商店|应用商店|线上环境|生产环境|服务器|公网|域名"
)
_QUOTED = re.compile(r"「[^」]*」|『[^』]*』")
_NEGATION = re.compile(r"(?i)\b(?:do not|don't|dont|never|not|no|without|must not|mustn't)\b|不要|别|禁止|不得|勿|不能|不可")
# a write verb right after one of these is a prohibition ("Do not modify x", "Never edit x", "不要修改 x"):
# the paths after it are fenced off, not write targets
_NEGATED_BEFORE = re.compile(
    r"(?i)\b(?:do\s+not|don't|dont|never|must\s+not|mustn't|should\s+not|shouldn't|cannot|can't|without)"
    r"\s+(?:[a-z]+\s+)?$"
    r"|(?:不要|别|禁止|不得|勿|不能|不可|不准|不许)\s*$"
)


def _effort_missing(ctx: GuardContext) -> str | None:
    effort = ctx.effort
    if not effort:
        return "no effort tier (EFFORT.txt, the card's effort field, or a planner choice with its reason)"
    if effort not in EFFORTS:
        return f"effort {effort!r} is not one of {', '.join(EFFORTS)}"
    if _text(ctx.profile.get("effort_source")) == "planner" and not _text(ctx.profile.get("effort_reason")):
        return f"the planner chose effort {effort} without saying why"
    return None


def _effort_streak(ctx: GuardContext) -> str | None:
    if _text(ctx.profile.get("same_effort_reason")) or ctx.has_file(SAME_EFFORT_FILE):
        return None
    at_release = ctx.settings.effort_streak_at == "release"
    kind = "release" if at_release else "submit"
    window = timedelta(minutes=ctx.settings.effort_streak_minutes)
    events = sorted((e for e in ctx.history if e.kind == kind and ctx.now - window <= e.at <= ctx.now
                     and not (at_release and ctx.lane and e.lane and e.lane != ctx.lane)), key=lambda e: e.at)
    run = 1
    for event in reversed(events):
        if event.effort != ctx.effort:
            break
        run += 1
    if run < ctx.settings.effort_streak:
        return None
    what = f"releases on lane {ctx.lane}" if at_release and ctx.lane else "releases" if at_release else "submissions"
    return (f"{run} {what} in a row at effort {ctx.effort} within {ctx.settings.effort_streak_minutes:g} min, this one "
            f"included, and no same_effort_reason or {SAME_EFFORT_FILE}")


def _time_box_missing(ctx: GuardContext) -> str | None:
    for key in ("time_box_minutes", "max_minutes"):
        value = ctx.profile.get(key)
        if _is_number(value) and value > 0:
            return None
    if _TIME_BOX.search(ctx.brief):
        return None
    return "neither the brief nor the card states a time box"


def _time_box_lines(brief: str) -> list[str]:
    lines = brief.splitlines()
    found: list[str] = []
    for index, line in enumerate(lines):
        match = _TIME_BOX.search(line)
        if not match:
            continue
        found.append(line.strip())
        rest = _TIME_BOX.sub("", line).strip(" \t#:：*-_|")
        if len(rest) < 3:  # a heading: the box is on the next non-empty line
            following = next((item.strip() for item in lines[index + 1:] if item.strip()), "")
            if following:
                found.append(following)
    return found


def _time_box_absolute(ctx: GuardContext) -> str | None:
    for line in _time_box_lines(ctx.brief):
        for regex in (_CLOCK, _AM_PM, _DATE, _RELATIVE_TO_NOW):
            match = regex.search(line)
            if match:
                return f"time box {_clip(line)!r} uses {match.group(0).strip()!r}, not a duration from the run's own start"
    return None


def _round_number(ctx: GuardContext) -> tuple[int, str] | None:
    found: list[tuple[int, str]] = []
    value = ctx.profile.get("round")
    if _is_int(value):
        found.append((value, f"profile round {value}"))
    name = ctx.folder.rstrip("/").rsplit("/", 1)[-1]
    for match in _ROUND_IN_NAME.finditer(name):
        found.append((int(match.group(1)), f"folder {name!r}"))
    for match in _ROUND_IN_BRIEF.finditer(ctx.brief):
        number = int(match.group(1) or match.group(2))
        found.append((number, f"brief says {_clip(match.group(0).strip())!r}"))
    return max(found) if found else None


def _round_budget(ctx: GuardContext) -> str | None:
    found = _round_number(ctx)
    if found is None or found[0] <= ctx.settings.round_budget:
        return None
    return f"round {found[0]} ({found[1]}) is over the budget of {ctx.settings.round_budget}"


def _restart_same_goal(ctx: GuardContext) -> str | None:
    window = timedelta(hours=ctx.settings.restart_window_hours)
    cancels = _same_goal(ctx, window, ["cancel"])
    if len(cancels) < ctx.settings.restart_limit:
        return None
    return (f"this goal was cancelled and restarted {len(cancels)} time(s) in the last "
            f"{ctx.settings.restart_window_hours:g} h (limit {ctx.settings.restart_limit})")


def _premium(ctx: GuardContext) -> str | None:
    found = []
    if ctx.effort and ctx.effort in ctx.settings.premium_efforts:
        found.append(f"effort {ctx.effort}")
    models = [_text(ctx.profile.get("model"))] + _texts(ctx.profile.get("fallback_models"))
    for model in filter(None, models):
        if any(fnmatch.fnmatchcase(model.casefold(), pattern.casefold()) for pattern in ctx.settings.premium_models):
            found.append(f"model {model}")
    return f"premium {', '.join(found)}" if found else None


def _failover_costlier(ctx: GuardContext) -> str | None:
    origin, lane = _text(ctx.profile.get("failover_from")), ctx.lane
    costs = ctx.settings.lane_costs
    if not origin or not lane or origin == lane:
        return None
    before, after = costs.get(origin, 1.0), costs.get(lane, 1.0)
    if after <= before:
        return None
    return f"failover from {origin} (cost {before:g}) to {lane} (cost {after:g})"


def _duplicate_running(ctx: GuardContext) -> str | None:
    own_id = _text(ctx.profile.get("id"))
    goal, folder = goal_key(ctx.goal), _folder_path(ctx.folder)
    for task in _tasks(ctx.snapshot.get("running")):
        task_id = _text(task.get("id"))
        if own_id and task_id == own_id:
            continue
        label = f"task {task_id or '?'}" + (f" on lane {_text(task.get('lane'))}" if _text(task.get("lane")) else "")
        if folder and _folder_path(_text(task.get("folder"))) == folder:
            return f"{label} already runs in the same folder {ctx.folder!r}"
        if goal and goal_key(_text(task.get("goal"))) == goal:
            return f"{label} already runs the same goal {ctx.goal!r}"
    return None


def _disk_floor(ctx: GuardContext) -> str | None:
    free = ctx.snapshot.get("disk_free_mb")
    output = ctx.profile.get("output_mb", 0)
    output = output if _is_number(output) and output > 0 else 0
    floor = ctx.settings.disk_free_mb_min
    if free - output >= floor:
        return None
    if output:
        return f"{free:.0f} MB free minus a {output:.0f} MB output estimate is below the {floor:.0f} MB floor"
    return f"{free:.0f} MB free is below the {floor:.0f} MB floor"


def _lane_script_changed(ctx: GuardContext) -> str | None:
    current = ctx.snapshot.get("script_hashes")
    changed = []
    for task in _tasks(ctx.snapshot.get("running")):
        lane = _text(task.get("lane"))
        started_with, now_hash = _text(task.get("script_hash")), _text(current.get(lane))
        if ctx.lane and lane != ctx.lane:
            continue
        if started_with and now_hash and started_with != now_hash:
            changed.append(f"task {_text(task.get('id')) or '?'} on lane {lane}")
    if not changed:
        return None
    return f"the lane script changed after {', '.join(changed)} started; run a versioned copy instead"


def _brief_scope(ctx: GuardContext) -> str | None:
    allowed = _texts(ctx.profile.get("allowed_writes"))
    root = _text(ctx.profile.get("project_root"))
    outside = list(dict.fromkeys(path for path in write_targets(ctx.brief) if not _allowed(path, allowed, ctx.folder, root)))
    # a card's done_when paths are resolved against the project root, so they are not tried under the task folder
    criteria = [path for path in dict.fromkeys(_clean_path(item) for item in _texts(ctx.profile.get("done_paths")))
                if path not in outside and not write_list_covers(path, allowed, ctx.folder, root)]
    if not outside and not criteria:
        return None
    shown = ", ".join(allowed[:5]) + (f" and {len(allowed) - 5} more" if len(allowed) > 5 else "")
    parts = [f"the brief writes to {', '.join(outside)}"] if outside else []
    if criteria:
        parts.append(f"the done criteria need {', '.join(criteria)}")
    return f"{' and '.join(parts)}, outside the write list ({shown}) and the task folder"


def inside_write_list(path: str, allowed: Sequence[str], folder: str = "", root: str = "") -> bool:
    """Whether ``path`` lands inside the write list ``allowed`` (globs) or the task folder, by
    the rule the ``brief-scope-vs-allowed-writes`` guard uses (brief lint uses it too)."""
    return _allowed(_clean_path(path), allowed, folder, root)


def write_list_covers(path: str, allowed: Sequence[str], folder: str = "", root: str = "") -> bool:
    """Whether ``path``, read from the project root, is inside the write list or the task folder.

    Stricter than ``inside_write_list``: a relative path is not tried under the task folder or
    under an absolute entry. It is for paths whose base is known: a card's ``done_when`` paths
    (the gate resolves them against the project root) and the files of a folder listing."""
    candidate = _normal(_clean_path(path))
    if not candidate:
        return False
    base = _normal(root) if root else ""
    zones = [zone for zone in (_normal(entry) for entry in (*allowed, folder)) if zone]
    absolute = [zone if _ABSOLUTE.match(zone) else _normal(f"{base}/{zone}")
                for zone in zones if _ABSOLUTE.match(zone) or base]
    if _ABSOLUTE.match(candidate):
        return _inside(candidate, absolute)
    if candidate != ".." and not candidate.startswith("../") and _inside(candidate, [zone for zone in zones if not _ABSOLUTE.match(zone)]):
        return True
    return bool(base) and _inside(_normal(f"{base}/{candidate}"), absolute)


def _unsourced_conditionals(ctx: GuardContext) -> str | None:
    citation = re.compile(ctx.settings.citation_pattern)
    found = []
    for clause in _clauses(ctx.brief):
        if any(regex.search(clause) for regex in _CONDITIONAL) and not citation.search(clause):
            found.append(_clip(clause))
    if not found:
        return None
    shown = "; ".join(repr(item) for item in found[:3])
    return f"{len(found)} conditional rule(s) without a cited decision: {shown}"


def _review(ctx: GuardContext) -> Mapping[str, Any]:
    review = ctx.records.get("review")
    return review if isinstance(review, Mapping) else {}


def _review_evidence(ctx: GuardContext) -> str | None:
    review = _review(ctx)
    problems = []
    items = review.get("items")
    count = len(items) if isinstance(items, (list, tuple)) else items if _is_int(items) else None
    evidence = review.get("evidence") or []
    evidence = evidence if isinstance(evidence, (list, tuple)) else []
    if count is not None and len(evidence) < count:
        problems.append(f"{len(evidence)} evidence image(s) for {count} item(s)")
    small = []
    for entry in evidence:
        size = _image_size(entry)
        kind = _text(entry.get("kind")).casefold() if isinstance(entry, Mapping) else ""
        name = _text(entry.get("path")) if isinstance(entry, Mapping) else _text(entry)
        if kind in ("thumbnail", "contact-sheet", "contact_sheet", "sheet", "grid"):
            small.append(f"{name or '?'} is a {kind}")
        elif size and max(size) < ctx.settings.min_evidence_px:
            small.append(f"{name or '?'} is {size[0]}x{size[1]}")
    if small:
        problems.append(f"below {ctx.settings.min_evidence_px} px or tiled: {', '.join(small[:5])}")
    score, own = review.get("score"), review.get("self_score")
    if _is_number(score) and _is_number(own) and math.isclose(score, own, abs_tol=1e-9):
        problems.append(f"the review score {score:g} equals the worker's self-score")
    return "; ".join(problems) if problems else None


def _reviewer_leniency(ctx: GuardContext) -> str | None:
    review = _review(ctx)
    reviewer, verifier = _scores(review.get("reviewer_score")), _scores(review.get("verifier_score"))
    if not reviewer or not verifier:
        return None
    if len(reviewer) == len(verifier):
        gap = sum(a - b for a, b in zip(reviewer, verifier)) / len(reviewer)
    else:
        gap = sum(reviewer) / len(reviewer) - sum(verifier) / len(verifier)
    if gap < ctx.settings.leniency_threshold - 1e-9:
        return None
    return f"the reviewer scores {gap:.2f} above the verifier on average (threshold {ctx.settings.leniency_threshold:g}); use the verifier's score"


def _banned_assets(ctx: GuardContext) -> str | None:
    banned = []
    for name in _manifest_names(ctx.records.get("manifest")):
        for pattern in ctx.settings.deny_assets:
            if fnmatch.fnmatchcase(name.casefold(), pattern.casefold()):
                banned.append(f"{name} ({pattern})")
                break
    return f"the manifest holds denied asset(s): {', '.join(banned[:10])}" if banned else None


def _public_action(ctx: GuardContext) -> str | None:
    kinds = {kind.casefold() for kind in ctx.settings.public_task_types}
    for key in ("task_type", "category"):
        value = _text(ctx.profile.get(key))
        if value and value.casefold() in kinds:
            return f"{key} {value} is a public action"
    for clause in _clauses(ctx.brief):
        text = _QUOTED.sub(" ", clause)
        for regex in _PUBLIC:
            for match in regex.finditer(text):
                if _NEGATION.search(text[: match.start()]):
                    continue
                return f"the brief asks for a public action: {_clip(clause)!r}"
        if not _PUBLIC_TARGET.search(text):
            continue
        for regex in _PUBLIC_AMBIGUOUS:
            for match in regex.finditer(text):
                if _NEGATION.search(text[: match.start()]):
                    continue
                return f"the brief asks for a public action: {_clip(clause)!r}"
    return None


def _has_records(key: str) -> Callable[[GuardContext], bool]:
    return lambda ctx: key in ctx.records


BUILTIN_GUARDS: tuple[Guard, ...] = (
    Guard(
        name="effort-missing",
        incident="a batch ran at whatever tier a template defaulted to, because no card stated its effort",
        applies=lambda ctx: True,
        detect=_effort_missing,
        action="refuse",
        reason="state an effort tier, or let the planner choose one and say why",
        checks="profile.effort is missing or invalid, or effort_source is 'planner' with no effort_reason",
        examples=Examples(
            passing=({"profile": {"effort": "medium"}},
                     {"profile": {"effort": "high", "effort_source": "planner", "effort_reason": "large refactor"}}),
            failing=({"profile": {}}, {"profile": {"effort": "high", "effort_source": "planner"}},
                     {"profile": {"effort": "huge"}}),
        ),
    ),
    Guard(
        name="effort-streak",
        incident="many submissions in a row used one effort tier copied from a template, whatever the task",
        applies=lambda ctx: bool(ctx.effort) and ctx.settings.effort_streak_at != "off",
        detect=_effort_streak,
        action="refuse",
        reason=f"the same effort many times in a row needs a stated reason (same_effort_reason or {SAME_EFFORT_FILE})",
        checks="history events of the effort_streak_at kind ('release': the governor's own releases on this lane; "
               "'submit': submissions; 'off': none) inside effort_streak_minutes ending in a run of the same effort, this one "
               f"included, of effort_streak or more; same_effort_reason or {SAME_EFFORT_FILE} passes",
        examples=Examples(
            passing=(
                {"profile": {"effort": "high", "lane": "a"},
                 "history": [{"kind": "release", "lane": "a", "effort": e, "minutes_ago": m}
                             for e, m in (("high", 4), ("low", 3), ("high", 2), ("high", 1))]},
                {"profile": {"effort": "high", "same_effort_reason": "one batch of identical fixes"},
                 "history": [{"kind": "release", "effort": "high", "minutes_ago": m} for m in (4, 3, 2, 1)]},
                {"profile": {"effort": "high"}, "files": [SAME_EFFORT_FILE],
                 "history": [{"kind": "release", "effort": "high", "minutes_ago": m} for m in (4, 3, 2, 1)]},
                {"profile": {"effort": "high"},
                 "history": [{"kind": "release", "effort": "high", "minutes_ago": m} for m in (50, 45, 2, 1)]},
                {"profile": {"effort": "high", "lane": "a"},
                 "history": [{"kind": "release", "lane": "b", "effort": "high", "minutes_ago": m} for m in (4, 3, 2, 1)]},
                {"profile": {"effort": "high"},
                 "history": [{"kind": "submit", "effort": "high", "minutes_ago": m} for m in (4, 3, 2, 1)]},
                {"profile": {"effort": "high"}, "settings": {"effort_streak_at": "off"},
                 "history": [{"kind": "release", "effort": "high", "minutes_ago": m} for m in (4, 3, 2, 1)]},
            ),
            failing=({"profile": {"effort": "high", "lane": "a"},
                      "history": [{"kind": "release", "lane": "a", "effort": "high", "minutes_ago": m} for m in (20, 15, 10, 5)]},
                     {"profile": {"effort": "high"}, "settings": {"effort_streak_at": "submit"},
                      "history": [{"kind": "submit", "effort": "high", "minutes_ago": m} for m in (20, 15, 10, 5)]}),
        ),
    ),
    Guard(
        name="time-box-missing",
        incident="a long job ran for many hours because its brief had no stop point",
        applies=lambda ctx: True,
        detect=_time_box_missing,
        action="refuse",
        reason="give the task a time box: a duration measured from the run's own start",
        checks="no 'time box' in the brief and no positive profile.time_box_minutes or profile.max_minutes",
        examples=Examples(
            passing=({"brief": "Fix the parser.\nTIME BOX: 45 minutes from the run's own start."},
                     {"brief": "Fix the parser.", "profile": {"time_box_minutes": 45}}),
            failing=({"brief": "Fix the parser and keep going until every test passes."},),
        ),
    ),
    Guard(
        name="time-box-absolute-clock",
        incident="a queued job's time box was a clock time that had passed before the job even started",
        applies=lambda ctx: bool(_TIME_BOX.search(ctx.brief)),
        detect=_time_box_absolute,
        action="refuse",
        reason="write the time box as a duration from the run's own start, not a clock time or 'from now'",
        checks="the time-box line (or the line after a time-box heading) holds a clock time, a date, am/pm or 'from now'",
        examples=Examples(
            passing=({"brief": "TIME BOX: 90 minutes from the run's own start."},
                     {"brief": "## Time box\n2 hours of work, then hand off."}),
            failing=({"brief": "TIME BOX: stop by 03:15."}, {"brief": "Time box: two hours from now."},
                     {"brief": "## Time box\nfinish before 11pm"}, {"brief": "时间盒：今晚 23:00 前结束。"}),
        ),
    ),
    Guard(
        name="rework-round-budget",
        incident="a work package went through round after round of rework without anyone deciding it should",
        applies=lambda ctx: True,
        detect=_round_budget,
        action=REQUIRE + APPROVAL_FILES["rework-round-budget"],
        reason="rounds above the budget need the owner's approval file",
        checks="round number from profile.round, the folder name (_r3, round-3) or the brief ('Round: 3', 第3轮) above round_budget",
        examples=Examples(
            passing=({"folder": "tasks/fix_door_r2"}, {"folder": "tasks/fix_door_r3", "files": ["BRIEF.md", "ROUND_OK.txt"]},
                     {"folder": "tasks/r2d2_model"}),
            failing=({"folder": "tasks/fix_door_r3"}, {"folder": "tasks/fix_door", "brief": "Round: 4\nPolish the door."},
                     {"profile": {"round": 3}}),
        ),
    ),
    Guard(
        name="restart-same-goal",
        incident="a running job was cancelled and relaunched again and again with small brief changes",
        applies=lambda ctx: bool(ctx.goal or ctx.folder),
        detect=_restart_same_goal,
        action=REQUIRE + APPROVAL_FILES["restart-same-goal"],
        reason="another restart of the same goal needs approval; put later notes in the next round instead",
        checks="history 'cancel' events of the same goal (or folder) within restart_window_hours, at least restart_limit",
        examples=Examples(
            passing=(
                {"profile": {"goal": "Fix the login form"}, "history": [{"kind": "cancel", "goal": "Fix the login form", "hours_ago": 2}]},
                {"profile": {"goal": "Fix the login form"},
                 "history": [{"kind": "cancel", "goal": "Fix the login form", "hours_ago": h} for h in (30, 2)]},
                {"profile": {"goal": "Fix the login form"}, "files": ["RESTART_OK.txt"],
                 "history": [{"kind": "cancel", "goal": "Fix the login form", "hours_ago": h} for h in (5, 1)]},
            ),
            failing=(
                {"profile": {"goal": "Fix the login form"},
                 "history": [{"kind": "cancel", "goal": "fix the  login form!", "hours_ago": h} for h in (5, 1)]},
                {"folder": "tasks/login_r2", "history": [{"kind": "cancel", "folder": "tasks/login_r1", "hours_ago": h} for h in (3, 1)]},
            ),
        ),
    ),
    Guard(
        name="premium-model-needs-approval",
        incident="bulk work burned the most expensive model because a tier or a fallback resolved to it unnoticed",
        applies=lambda ctx: True,
        detect=_premium,
        action=REQUIRE + APPROVAL_FILES["premium-model-needs-approval"],
        reason="premium efforts and models, on the lane or any fallback, need the owner's approval file",
        checks="profile.effort in premium_efforts, or profile.model / profile.fallback_models matching premium_models",
        examples=Examples(
            passing=({"profile": {"effort": "high", "model": "model-standard"}, "settings": {"premium_models": ["*-premium"]}},
                     {"profile": {"effort": "max"}, "files": ["PREMIUM_OK.txt"]}),
            failing=({"profile": {"effort": "ultra"}},
                     {"profile": {"effort": "high", "model": "model-standard", "fallback_models": ["model-premium"]},
                      "settings": {"premium_models": ["*-premium"]}}),
        ),
    ),
    Guard(
        name="failover-to-costlier-lane",
        incident="a job that ran out of quota failed over to a more expensive lane without anyone approving the cost",
        applies=lambda ctx: bool(_text(ctx.profile.get("failover_from"))),
        detect=_failover_costlier,
        action=REQUIRE + APPROVAL_FILES["failover-to-costlier-lane"],
        reason="failing over to a costlier lane needs approval; otherwise wait for the reset",
        checks="profile.failover_from and profile.lane, compared by lane_costs (default 1)",
        examples=Examples(
            passing=({"profile": {"lane": "lane-b", "failover_from": "lane-a"}, "settings": {"lane_costs": {"lane-a": 1, "lane-b": 1}}},
                     {"profile": {"lane": "premium", "failover_from": "standard"}, "files": ["FAILOVER_OK.txt"],
                      "settings": {"lane_costs": {"standard": 1, "premium": 5}}}),
            failing=({"profile": {"lane": "premium", "failover_from": "standard"},
                      "settings": {"lane_costs": {"standard": 1, "premium": 5}}},),
        ),
    ),
    Guard(
        name="duplicate-goal-running",
        incident="two agents worked on the same goal or the same folder at once and overwrote each other",
        applies=lambda ctx: bool(ctx.snapshot.get("running")),
        detect=_duplicate_running,
        action="refuse",
        reason="the same goal or task folder is already running",
        checks="snapshot.running entries with the same folder or the same normalised goal (round markers ignored)",
        examples=Examples(
            passing=({"folder": "tasks/login", "profile": {"goal": "Fix the login form"},
                      "snapshot": {"running": [{"id": "7", "goal": "Write the release notes", "folder": "tasks/notes"}]}},
                     {"folder": "tasks/login", "profile": {"id": "7", "goal": "Fix the login form"},
                      "snapshot": {"running": [{"id": "7", "goal": "Fix the login form", "folder": "tasks/login"}]}}),
            failing=({"profile": {"goal": "Fix the login form r2", "lane": "lane-b"},
                      "snapshot": {"running": [{"id": "7", "goal": "fix the login form", "lane": "lane-a"}]}},
                     {"folder": "tasks/login", "profile": {"goal": "Another wording"},
                      "snapshot": {"running": [{"id": "8", "goal": "Something else", "folder": "tasks/login/"}]}}),
        ),
    ),
    Guard(
        name="disk-floor",
        incident="a heavy-output job filled the system disk and stalled every other job",
        applies=lambda ctx: ctx.settings.disk_free_mb_min > 0 and _is_number(ctx.snapshot.get("disk_free_mb")),
        detect=_disk_floor,
        action="hold",
        reason="free disk space, after the task's output estimate, would fall below the floor",
        checks="snapshot.disk_free_mb minus profile.output_mb below disk_free_mb_min (0 = off)",
        examples=Examples(
            passing=({"snapshot": {"disk_free_mb": 80000}, "settings": {"disk_free_mb_min": 50000}},
                     {"snapshot": {"disk_free_mb": 10}}),
            failing=({"snapshot": {"disk_free_mb": 40000}, "settings": {"disk_free_mb_min": 50000}},
                     {"snapshot": {"disk_free_mb": 60000}, "profile": {"output_mb": 20000}, "settings": {"disk_free_mb_min": 50000}}),
        ),
    ),
    Guard(
        name="lane-script-changed-while-running",
        incident="a lane's launch script was edited in place while jobs were running it, and they broke mid-run",
        applies=lambda ctx: isinstance(ctx.snapshot.get("script_hashes"), Mapping),
        detect=_lane_script_changed,
        action="warn",
        reason="edit a versioned copy of a lane script and point new jobs at it; running jobs keep the old one",
        checks="snapshot.running[].script_hash (hash at start) differs from snapshot.script_hashes[lane] for this lane",
        examples=Examples(
            passing=({"profile": {"lane": "a"}, "snapshot": {"script_hashes": {"a": "h1"}, "running": [{"id": "1", "lane": "a", "script_hash": "h1"}]}},
                     {"profile": {"lane": "b"}, "snapshot": {"script_hashes": {"a": "h2"}, "running": [{"id": "1", "lane": "a", "script_hash": "h1"}]}}),
            failing=({"profile": {"lane": "a"}, "snapshot": {"script_hashes": {"a": "h2"}, "running": [{"id": "1", "lane": "a", "script_hash": "h1"}]}},),
        ),
    ),
    Guard(
        name="brief-scope-vs-allowed-writes",
        incident="a brief asked for writes outside the task's declared write list, so the job stopped or wrote where it should not",
        applies=lambda ctx: bool(_texts(ctx.profile.get("allowed_writes"))),
        detect=_brief_scope,
        action="refuse",
        reason="every path the brief writes to must be inside the declared write list",
        checks="paths after a write verb or on a Files / Output / Proof / Done-when line or section (not in Context / Read / "
               "See ones) outside profile.allowed_writes (globs) and the task folder; relative paths are also tried under "
               "the task folder, profile.project_root and each absolute entry. Also profile.done_paths (the files the "
               "card's done_when checks need), read from the project root as the gate reads them",
        examples=Examples(
            passing=({"brief": "Read `docs/spec.md` and write the report to `out/report.md`.", "profile": {"allowed_writes": ["out/**"]}},
                     {"brief": "Copy the template from `assets/base/template.png` to `out/a.png`.", "profile": {"allowed_writes": ["out/"]}},
                     {"brief": "Save notes.md next to the brief.", "profile": {"allowed_writes": ["out/**"]}},
                     {"brief": "Write new strings for every locale (zh-Hans/zh-Hant/en/ja) and cover each `.cpp/.inl/.h` file.",
                      "profile": {"allowed_writes": ["out/**"]}},
                     {"brief": "- Files: `PROOF/J02/key_conflicts.csv`\n\n## Context\n- the harness in `QA/some_folder_20261213/`",
                      "folder": "/srv/work/tasks/t1", "profile": {"allowed_writes": ["/srv/work/tasks/t1/"]}},
                     {"brief": "Write the report to `out/report.md`.",
                      "folder": "work/t1",
                      "profile": {"allowed_writes": ["out/**"], "done_paths": ["out/report.md", "work/t1/DONE.txt"]}}),
            failing=({"brief": "Write the report to `out/report.md` and update `src/app/config.py`.", "profile": {"allowed_writes": ["out/**"]}},
                     {"brief": "## Outputs\n- out/report.md\n- build/logs/run.txt", "profile": {"allowed_writes": ["out/**"]}},
                     {"brief": "Save the log to `/var/log/run.log`.", "folder": "/srv/work/tasks/t1",
                      "profile": {"allowed_writes": ["/srv/work/tasks/t1/"]}},
                     {"brief": "Write the report to `out/report.md`.",
                      "folder": "work/t1",
                      "profile": {"allowed_writes": ["out/**"], "done_paths": ["out/report.md", "proof/run.xml"]}}),
        ),
    ),
    Guard(
        name="unsourced-conditional-rules",
        incident="a brief carried 'if X, skip Y' rules nobody had decided, and the worker used them to skip work",
        applies=lambda ctx: True,
        detect=_unsourced_conditionals,
        action="warn",
        reason="conditional skips and fallbacks must cite the decision they come from, or be confirmed first",
        checks="'if ..., instead/skip/fall back ...' (and Chinese 如果...就/跳过) clauses with no match for citation_pattern",
        examples=Examples(
            passing=({"brief": "If the import fails, skip the preview step (owner decision D12)."},
                     {"brief": "Build the scene and run the tests."}),
            failing=({"brief": "If the import fails, skip the preview step and continue."},
                     {"brief": "如果导入失败，就跳过预览步骤。"}),
        ),
    ),
    Guard(
        name="review-evidence",
        incident="a review was scored from thumbnails and the worker's own score, and broken items passed",
        applies=_has_records("review"),
        detect=_review_evidence,
        action="refuse",
        reason="a review needs one full-size evidence image per item and its own score",
        checks="records.review: fewer evidence images than items, images below min_evidence_px or tiled, score equal to self_score",
        examples=Examples(
            passing=({"records": {"review": {"items": 2, "score": 7.0, "self_score": 8.0, "evidence": [
                {"path": "a.png", "width": 1920, "height": 1080}, {"path": "b.png", "width": 1920, "height": 1080}]}}},),
            failing=({"records": {"review": {"items": 3, "score": 8, "self_score": 8,
                                             "evidence": [{"path": "sheet.png", "width": 1024, "height": 1024}]}}},
                     {"records": {"review": {"items": ["a", "b"], "evidence": ["a.png", {"path": "b.png", "kind": "contact-sheet"}]}}}),
        ),
    ),
    Guard(
        name="reviewer-leniency",
        incident="a reviewer who also directed the work scored it consistently higher than an independent verifier",
        applies=lambda ctx: bool(_review(ctx)),
        detect=_reviewer_leniency,
        action="warn",
        reason="the reviewer is more lenient than the verifier; the verifier's score decides",
        checks="mean of records.review.reviewer_score minus verifier_score (numbers or per-item lists) at or above leniency_threshold",
        examples=Examples(
            passing=({"records": {"review": {"reviewer_score": 7.0, "verifier_score": 6.9}}},
                     {"records": {"review": {"reviewer_score": 7.0}}}),
            failing=({"records": {"review": {"reviewer_score": [7.5, 7.0, 7.2], "verifier_score": [6.9, 6.6, 6.8]}}},),
        ),
    ),
    Guard(
        name="banned-asset-in-manifest",
        incident="an asset the owner had banned came back in a later package",
        applies=lambda ctx: bool(ctx.settings.deny_assets) and "manifest" in ctx.records,
        detect=_banned_assets,
        action="refuse",
        reason="the package uses an asset on the owner's deny list",
        checks="records.manifest names (strings, or name/path/id entries) matching deny_assets globs, ignoring case",
        examples=Examples(
            passing=({"records": {"manifest": ["SM_Rock_01"]}, "settings": {"deny_assets": ["*Placeholder*"]}},
                     {"records": {"manifest": ["SM_Placeholder_Tree"]}}),
            failing=({"records": {"manifest": {"assets": [{"name": "SM_Rock_01"}, {"name": "SM_Placeholder_Tree"}]}},
                      "settings": {"deny_assets": ["*placeholder*"]}},),
        ),
    ),
    Guard(
        name="public-action-needs-approval",
        incident="a job published or deployed something public that the owner had not chosen",
        applies=lambda ctx: True,
        detect=_public_action,
        action=REQUIRE + APPROVAL_FILES["public-action-needs-approval"],
        reason="publishing, deploying or posting needs the owner's approval file naming the chosen option",
        checks="task_type/category in public_task_types, or publish/deploy/push/release wording (EN and ZH) not negated in its clause; go live / 上线 only with a public target in the clause; 「quoted」 text ignored",
        examples=Examples(
            passing=({"brief": "Prepare the release notes draft. Do not publish anything."},
                     {"brief": "Publish the package to the registry.", "files": ["PUBLIC_OK.txt"]},
                     {"brief": "Release the lock when you are done. Fix the deploy script and push the branch."},
                     {"brief": "Every built feature goes live in the next build (「都上线」)."},
                     {"brief": "功能上线前先截图评分。"}),
            failing=({"brief": "Build the site and deploy it to production."}, {"brief": "Run `npm publish` when the tests pass."},
                     {"profile": {"task_type": "publish"}}, {"brief": "完成后发布到线上。"},
                     {"brief": "The new page goes live on the website tonight."}, {"brief": "今晚网站上线。"}),
        ),
    ),
)


# -- shared helpers --------------------------------------------------------------------


def goal_key(text: str) -> str:
    """A goal in comparable form: case, punctuation and round markers (r2, round 3, 第3轮) removed."""
    text = _text(text).casefold()
    text = _ROUND_IN_NAME.sub(" ", text)
    text = re.sub(r"第\s*\d+\s*轮", " ", text)
    text = re.sub(r"[\W_]+", " ", text)
    return " ".join(text.split())


def _folder_path(folder: str) -> str:
    return _slashes(folder).rstrip("/").casefold()


def _same_goal(ctx: GuardContext, window: timedelta, kinds: Sequence[str]) -> list[HistoryEvent]:
    goal = goal_key(ctx.goal)
    family = goal_key(ctx.folder.rstrip("/").rsplit("/", 1)[-1]) if ctx.folder else ""
    found = []
    for event in ctx.history:
        if kinds and event.kind not in kinds:
            continue
        if not ctx.now - window <= event.at <= ctx.now:
            continue
        same_goal = bool(goal) and goal_key(event.goal) == goal
        same_family = bool(family) and bool(event.folder) and goal_key(event.folder.rstrip("/").rsplit("/", 1)[-1]) == family
        if same_goal or same_family:
            found.append(event)
    return found


def write_targets(brief: str, *, read_contexts: bool = True) -> list[str]:
    """Paths the brief asks to write.

    A path counts only in a write context: a line labelled Files / Allowed / Output / Proof /
    Done when (or under such a heading; 文件, 输出, 证明, 验收 ... too), or after a write verb
    (write, create, save, output, add, update ...; 新建, 写入, 输出 ...). It is skipped in a read
    context: a Context / Read / See / References section or line (参考, 背景 ...), right after
    "from", "read", "see", "using" ..., or after a read cue (read, see, 参考 ...) in its clause
    that no later write verb overrides. A negated write verb ("Do not modify", "Never edit",
    "不要修改" ...) fences the paths after it off: they are not targets.

    A path is a code span or a word with a directory separator that looks like a path: its
    last part has a file extension of 1-6 ASCII letters and digits (one letter at least), or it
    ends with a separator or a folder glob (``/*``, ``/**``), or it starts at a drive, a root,
    ``./``, ``../`` or ``~/`` and has two or more parts. A list of locale codes (``zh-Hans/zh-Hant/en/ja``) or of extensions
    (``.cpp/.inl/.h``) is not a path; neither is a bare ``/`` or a run of words with slashes.

    ``read_contexts=False`` does not skip Context / Read / See sections and lines (brief lint
    uses it to count every write it can see as an output, so it does not ask for the file to
    exist); the cues inside a clause still apply."""
    targets: list[str] = []
    section = ""
    for line in brief.splitlines():
        heading = _HEADING.match(line)
        if heading:
            section = _context_kind(heading.group(1))
            continue
        line = _QUOTED_PATTERN.sub(r"\1", line)  # a regex is not a path, whatever its backslashes look like
        if section == "read" and read_contexts:
            continue
        label = _LINE_LABEL.match(line)
        kind = _context_kind(label.group(1)) if label else ""
        if kind == "read" and read_contexts:
            continue
        default = section == "write" or kind == "write"
        for clause in _SENTENCE.split(line):
            if not clause or not clause.strip():
                continue
            cues = sorted([(match.start(), not _NEGATED_BEFORE.search(clause[:match.start()]))
                           for match in _WRITE_VERB.finditer(clause)]
                          + [(match.start(), False) for match in _READ_VERB.finditer(clause)])
            for start, path in _paths(clause):
                if _READ_BEFORE.search(clause[:start]):
                    continue
                before = [writes for at, writes in cues if at < start]
                if before[-1] if before else default:
                    targets.append(path)
    return targets


def _context_kind(label: str) -> str:
    """``write`` for a Files / Output / Proof / Done-when label, ``read`` for a Context / Read /
    See label, else ``""``."""
    text = label.strip(" \t*_`#").strip()
    if _WRITE_LABEL.match(text):
        return "write"
    if _READ_LABEL.match(text):
        return "read"
    return ""


# the quoted regex of a ``file_matches`` check as a card describes it ("file X matches the pattern '...'")
_QUOTED_PATTERN = re.compile(r"""(matches the pattern )(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")""")
_WORD = re.compile(r"[^\s`'\"()\[\]{}<>,;，。；：（）「」、！？【】《》|]+")
_FILE_NAME_WITH_EXTENSION = re.compile(r".+\.(?=[A-Za-z0-9]{1,6}$)[0-9]*[A-Za-z][A-Za-z0-9]*")
_ROOTED = re.compile(r"^(?:[A-Za-z]:/|/|\./|\.\./|~/)")
_EXTENSION_ITEM = re.compile(r"\*?\.[A-Za-z0-9]{1,6}")
_LOCALE = re.compile(r"(?i)([a-z]{2,3})(?:[-_](?:[a-z]{4}|[a-z]{2}|\d{3}))*")
# ISO 639-1 language codes, plus a few common three-letter ones
_LANGUAGES = frozenset((
    "aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce ch co cr cs cu cv cy da de dv dz ee el "
    "en eo es et eu fa ff fi fj fo fr fy ga gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is it iu "
    "ja jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv mg mh mi mk ml mn mr ms mt my na "
    "nb nd ne ng nl nn no nr nv ny oc oj om or os pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg si sk sl sm sn so "
    "sq sr ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw ty ug uk ur uz ve vi vo wa wo xh yi yo za zh zu "
    "fil yue"
).split())


def _paths(clause: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    spans = [(match.start(), match.end()) for match in _CODE_SPAN.finditer(clause)]
    for match in _CODE_SPAN.finditer(clause):
        text = match.group(1).strip()
        if " " in text or "://" in text:
            continue
        if "/" in text or "\\" in text:
            if looks_like_path(text):
                found.append((match.start(), _clean_path(text)))
        elif _FILE_NAME_WITH_EXTENSION.fullmatch(text):
            found.append((match.start(), _clean_path(text)))  # a bare file name: a file in the task folder
    for match in _WORD.finditer(clause):
        if any(start <= match.start() < end for start, end in spans):
            continue
        word = match.group(0).rstrip(".:!?*").lstrip("*")
        if "://" in word or not ("/" in word or "\\" in word):
            continue
        if looks_like_path(word):
            found.append((match.start(), _clean_path(word)))
    return sorted(found)


def looks_like_path(token: str) -> bool:
    """Whether a token with a directory separator is a path a brief could write to (see
    ``write_targets``)."""
    path = _slashes(token)
    if "://" in path:
        return False
    parts = [part for part in path.split("/") if part]
    if not parts:
        return False  # "/" alone
    if len(parts) >= 2 and all(_EXTENSION_ITEM.fullmatch(part) for part in parts):
        return False  # .cpp/.inl/.h
    if len(parts) >= 2 and all((found := _LOCALE.fullmatch(part)) and found.group(1).casefold() in _LANGUAGES
                               for part in parts):
        return False  # zh-Hans/zh-Hant/en/ja
    if path.endswith("/") or parts[-1] in ("*", "**"):
        return True  # a folder, or every file under one
    if _FILE_NAME_WITH_EXTENSION.fullmatch(parts[-1]):
        return True
    return bool(_ROOTED.match(path)) and len(parts) >= 2


def _clean_path(path: str) -> str:
    path = _slashes(path)
    while path.startswith("./"):
        path = path[2:]
    return path.rstrip("/") or path


_ABSOLUTE = re.compile(r"^(?:[a-z]:(?:/|$)|/|~/)")


def _allowed(path: str, allowed: Sequence[str], folder: str, root: str = "") -> bool:
    """Whether a path the brief writes lands inside the write list or the task folder.

    An absolute path is compared with the absolute entries, and with relative entries and a
    relative task folder placed under ``root`` (the project root) when it is known. A relative
    path passes when it lands inside an entry or the task folder read as written (relative to
    the project root), under the task folder, under the project root, or under any absolute
    entry; only a path that climbs out with ``..`` can fail that way."""
    candidate = _normal(path)
    if "/" not in candidate:
        return True  # a bare file name is a file in the task folder
    base = _normal(root) if root else ""
    zones = [zone for zone in (_normal(entry) for entry in allowed) if zone]
    if folder:
        zones.append(_normal(folder))
    absolute = [zone if _ABSOLUTE.match(zone) else _normal(f"{base}/{zone}")
                for zone in zones if _ABSOLUTE.match(zone) or base]
    relative = [zone for zone in zones if not _ABSOLUTE.match(zone)]
    if _ABSOLUTE.match(candidate):
        return _inside(candidate, absolute)
    bases = ([_normal(folder)] if folder else []) + ([base] if base else [])
    bases += [_root_of(zone) for zone in zones if _ABSOLUTE.match(zone)]
    for item in [candidate, *(_normal(f"{start}/{candidate}") for start in bases)]:
        if item == ".." or item.startswith("../"):
            continue  # climbs out of where it was placed
        if _inside(item, absolute if _ABSOLUTE.match(item) else relative):
            return True
    return False


def _normal(path: str) -> str:
    """A path in comparable form: forward slashes, case folded, ``.`` and ``..`` resolved."""
    text = _slashes(path).casefold()
    if not text:
        return ""
    drive = ""
    found = re.match(r"^[a-z]:(?=/|$)", text)
    if found:
        drive, text = found.group(0), text[found.end():]
    if not text:
        return drive + "/"
    normal = posixpath.normpath(text)
    return drive + ("" if normal == "." else normal)


def _root_of(zone: str) -> str:
    """The folder part of a write-list entry, before its first glob."""
    parts = zone.split("/")
    for index, part in enumerate(parts):
        if "*" in part or "?" in part:
            return "/".join(parts[:index]) or "/"
    return zone


def _inside(candidate: str, zones: Sequence[str]) -> bool:
    for zone in zones:
        if "*" not in zone and "?" not in zone:
            if candidate == zone or candidate.startswith(zone.rstrip("/") + "/"):
                return True
            continue
        regex = glob_to_regex(zone)
        if regex.fullmatch(candidate) or regex.fullmatch(candidate + "/"):
            return True
        if zone.endswith("/**") and candidate == zone[:-3]:
            return True
    return False


def _clauses(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE.split(text) if part and part.strip()]


def _tasks(value: Any) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, (list, tuple)) else []


def _image_size(entry: Any) -> tuple[int, int] | None:
    if not isinstance(entry, Mapping):
        return None
    width, height = entry.get("width"), entry.get("height")
    if _is_number(width) and _is_number(height):
        return int(width), int(height)
    size = entry.get("size")
    if isinstance(size, (list, tuple)) and len(size) == 2 and all(_is_number(v) for v in size):
        return int(size[0]), int(size[1])
    if isinstance(size, str):
        match = re.fullmatch(r"\s*(\d+)\s*[xX×]\s*(\d+)\s*", size)
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


def _scores(value: Any) -> list[float]:
    if _is_number(value):
        return [float(value)]
    if isinstance(value, (list, tuple)) and value and all(_is_number(item) for item in value):
        return [float(item) for item in value]
    return []


def _manifest_names(manifest: Any) -> list[str]:
    if isinstance(manifest, Mapping):
        manifest = manifest.get("assets", [])
    names = []
    for item in manifest if isinstance(manifest, (list, tuple)) else ():
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, Mapping):
            names.extend(_text(item.get(key)) for key in ("name", "path", "id") if _text(item.get(key)))
    return names


def _compile(pattern: str, label: str, problems: list[str]) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error as exc:
        problems.append(f"{label} is not a valid regular expression: {exc}")
        return None


def _aware(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    return None


def _slashes(path: str) -> str:
    return path.replace("\\", "/").strip() if isinstance(path, str) else ""


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _texts(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    return [item.strip() for item in value if isinstance(item, str) and item.strip()] if isinstance(value, (list, tuple)) else []


def _clip(text: str, limit: int = 80) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


__all__ = [
    "ACTIONS", "APPROVAL_FILES", "BUILTIN_GUARDS", "EXAMPLE_NOW", "MATCHERS", "REQUIRE", "SAME_EFFORT_FILE", "STREAK_AT",
    "VERDICTS",
    "ExampleResult", "Examples", "Guard", "GuardContext", "GuardError", "GuardHit", "GuardSet", "GuardSettings",
    "HistoryEvent", "accept_proposal", "builtin_guards", "context_from_dict", "evaluate", "goal_key",
    "guard_set_from_table", "list_proposals", "load_guards", "load_rules_file", "looks_like_path", "parse_rules",
    "proposals_dir", "render_hits", "render_results", "test_examples", "verdict", "write_targets",
]  # fmt: skip
