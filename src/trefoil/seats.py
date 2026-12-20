"""Seats: commander, executor and writer, each mapped to a lane, each with a brief template.

``render(seat, fields)`` fills a seat template from ``seats/`` and returns the brief:
YAML front matter, the owner's authorization line at the top when there is one, the
filled template, and the owner's hard limits from ``[policy] hard_limits``, which are
appended to every brief whatever the template says (D39).

Configuration::

    [seats]
    commander = "claude"                 # seat = lane
    executor = { lane = "codex", template = "briefs/executor.md" }
    writer = "gemini"
    templates_dir = "seats"              # where <seat>.md is looked up first

    [seats.context_rules]                # sources a task type must cite (brieflint TF02)
    look = ["refs/approved/{subject}*"]
    ui-design = ["research/*.md"]

    [seats.lint]
    disabled = ["BL23"]
    severity = { BL24 = "error" }
    allowlist_width = 20   # TF09 warns when the write list covers more than this many files per file the brief names

    [policy]
    hard_limits = [
      "No real person's likeness without their consent.",
      { name = "no-malware", text = "No working malware.", patterns = ["(?i)ransomware"] },
    ]

Template syntax: ``{name}`` is a required field and ``{name?}`` an optional one. A line
whose optional fields are all empty is left out. A list fills a line that holds only
the field (after an optional bullet such as ``- [ ] ``) with one line per item. Lines
between ``<!-- when kind=copy,audit -->`` and ``<!-- end when -->`` are kept only when
the field has one of the listed values. Everything from ``<!-- end of template -->``
on (the sources) and the template's own front matter are not rendered.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

from trefoil.cards import SEATS, TaskCard
from trefoil.config import Config, ConfigError, load_extension_table
from trefoil.ownerwords import ANALYSIS_HEADING, fingerprint

__all__ = [
    "AUTHORIZATION_LABEL", "END_OF_TEMPLATE", "HARD_LIMITS_HEADING", "LIMITS_MARKER", "METADATA_FIELDS", "SEATS", "WRITER_KINDS",
    "HardLimit", "SeatError", "SeatSettings", "SeatsConfig", "card_fields", "ensure_hard_limits",
    "hard_limits_block", "hard_limits_from_table", "inject_authorization", "limits_hash", "load_seats",
    "load_template", "placeholders", "render", "seats_from_tables", "split_front_matter", "template_dirs",
]  # fmt: skip

DEFAULT_ALLOWLIST_WIDTH = 20.0  # TF09: a write list this many times wider than the brief's file list is worth a look
WRITER_KINDS = ("copy", "creative", "design", "audit")
AUTHORIZATION_LABEL = "Owner authorization:"
HARD_LIMITS_HEADING = "## Hard limits"
END_OF_TEMPLATE = "<!-- end of template -->"
# Fields that describe the brief rather than fill the template; they go to the front matter.
METADATA_FIELDS = (
    "brief_id", "version", "lane", "vendor", "task_type", "category", "kind", "subject", "origin", "siblings",
    "time_box_minutes", "owner_authorization", "owner_request", "mode",
)  # fmt: skip

_PLACEHOLDER = re.compile(r"(?<!\{)\{([a-z_][a-z0-9_]*)(\?)?\}(?!\})")
_LIST_PREFIX = re.compile(r"^\s*(?:[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)?$")
_WHEN = re.compile(r"^\s*<!--\s*when\s+([a-z_][a-z0-9_]*)\s*=\s*([^>]*?)\s*-->\s*$")
_END_WHEN = re.compile(r"^\s*<!--\s*end when\s*-->\s*$")
_COMMENT_LINE = re.compile(r"^\s*<!--.*-->\s*$")
_HEADING = re.compile(r"^(#{1,6})\s+\S")
_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
LIMITS_MARKER = re.compile(r"<!--\s*hard-limits\s+sha256:([0-9a-f]+)\s*-->")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_REPO_SEATS = Path(__file__).resolve().parents[2] / "seats"  # the templates of a source checkout


class SeatError(ValueError):
    """Raised with every problem found while rendering a brief."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class HardLimit:
    """One content limit set by the owner. ``patterns`` (regular expressions) let routing
    block a card whose text matches; the text itself travels with every brief."""

    name: str
    text: str
    patterns: tuple[str, ...] = ()

    def matches(self, text: str) -> str | None:
        """The matched snippet when a pattern matches ``text``, else ``None``."""
        for pattern in self.patterns:
            match = re.search(pattern, text or "")
            if match:
                return match.group(0)
        return None


@dataclass(frozen=True)
class SeatSettings:
    seat: str
    lane: str
    template: str = ""  # a template file for this seat, relative to the project root


@dataclass(frozen=True)
class SeatsConfig:
    """The ``[seats]`` and ``[policy]`` tables."""

    root: Path | None = None
    seats: Mapping[str, SeatSettings] = field(default_factory=lambda: MappingProxyType({}))  # seat -> settings
    templates_dir: str = ""  # relative to the root; empty: <root>/seats, then the packaged templates
    context_rules: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))  # task type -> globs
    hard_limits: tuple[HardLimit, ...] = ()
    lint_disabled: frozenset[str] = frozenset()
    lint_severity: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))  # rule id -> error | warn
    lint_allowlist_width: float = DEFAULT_ALLOWLIST_WIDTH  # TF09: write list files per file the brief names; 0 = off

    def lane_for(self, seat: str) -> str | None:
        settings = self.seats.get(seat)
        return settings.lane if settings else None

    def seat_for(self, lane: str) -> str | None:
        """The first seat (commander, executor, writer order) mapped to ``lane``."""
        return next((seat for seat in SEATS if seat in self.seats and self.seats[seat].lane == lane), None)

    @property
    def limits_hash(self) -> str:
        return limits_hash(self.hard_limits)


# -- configuration -----------------------------------------------------------------------

_SEATS_KEYS = {*SEATS, "templates_dir", "context_rules", "lint"}


def seats_from_tables(
    seats_table: Mapping[str, Any] | None = None,
    policy_table: Mapping[str, Any] | None = None,
    config: Config | None = None,
    root: Path | None = None,
) -> SeatsConfig:
    """Read and validate ``[seats]`` and ``[policy]``. With a ``Config``, seat lanes must be
    known lanes. Raises ``ConfigError`` listing every problem."""
    seats_table = {} if seats_table is None else seats_table
    policy_table = {} if policy_table is None else policy_table
    problems: list[str] = []
    if not isinstance(seats_table, Mapping):
        problems.append("[seats] must be a table")
        seats_table = {}
    for key in seats_table:
        if key not in _SEATS_KEYS:
            problems.append(f"[seats] unknown key {key!r} (seats: {', '.join(SEATS)}; also templates_dir, context_rules, lint)")

    seats: dict[str, SeatSettings] = {}
    for seat in SEATS:
        if seat in seats_table:
            settings = _seat_from(seat, seats_table[seat], config, problems)
            if settings is not None:
                seats[seat] = settings

    templates_dir = seats_table.get("templates_dir", "")
    if not isinstance(templates_dir, str):
        problems.append("[seats] templates_dir must be a path")
        templates_dir = ""

    context_rules = _context_rules(seats_table.get("context_rules", {}), problems)
    disabled, severity, allowlist_width = _lint_settings(seats_table.get("lint", {}), problems)
    hard_limits = _hard_limits(policy_table, problems)

    if problems:
        raise ConfigError(problems)
    return SeatsConfig(
        root=Path(root) if root is not None else (config.root if config is not None else None),
        seats=MappingProxyType(seats),
        templates_dir=templates_dir.strip(),
        context_rules=MappingProxyType(context_rules),
        hard_limits=hard_limits,
        lint_disabled=frozenset(disabled),
        lint_severity=MappingProxyType(severity),
        lint_allowlist_width=allowlist_width,
    )


def load_seats(config: Config) -> SeatsConfig:
    """``[seats]`` and ``[policy]`` from ``trefoil.toml``."""
    return seats_from_tables(load_extension_table(config.root, "seats"), load_extension_table(config.root, "policy"), config)


def hard_limits_from_table(policy_table: Mapping[str, Any]) -> tuple[HardLimit, ...]:
    """``[policy] hard_limits`` alone. Raises ``ConfigError`` listing every problem."""
    problems: list[str] = []
    limits = _hard_limits(policy_table, problems)
    if problems:
        raise ConfigError(problems)
    return limits


def _seat_from(seat: str, raw: Any, config: Config | None, problems: list[str]) -> SeatSettings | None:
    where = f"[seats] {seat}"
    template = ""
    if isinstance(raw, Mapping):
        for key in raw:
            if key not in {"lane", "template"}:
                problems.append(f"{where} unknown key {key!r}")
        template = raw.get("template", "")
        if not isinstance(template, str):
            problems.append(f"{where} template must be a path")
            template = ""
        lane = raw.get("lane")
    else:
        lane = raw
    if not isinstance(lane, str) or not lane.strip():
        problems.append(f"{where} must name a lane: {seat} = \"lane\" or {seat} = {{ lane = \"...\" }}")
        return None
    lane = lane.strip()
    if config is not None and config.lane(lane) is None:
        problems.append(f"{where} names an unknown lane {lane!r}")
        return None
    return SeatSettings(seat=seat, lane=lane, template=template.strip())


def _context_rules(raw: Any, problems: list[str]) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, Mapping):
        problems.append("[seats.context_rules] must be a table of task_type = [globs]")
        return {}
    rules: dict[str, tuple[str, ...]] = {}
    for task_type, globs in raw.items():
        where = f"[seats.context_rules] {task_type}"
        if isinstance(globs, str):
            globs = [globs]
        if not isinstance(globs, list) or not globs or not all(isinstance(item, str) and item.strip() for item in globs):
            problems.append(f"{where} must be a non-empty list of path globs")
            continue
        bad = [item for item in globs if re.search(r"\{(?![a-z_][a-z0-9_]*\})", item) or "\\" in item]
        if bad:
            problems.append(f"{where} has malformed globs (use '/' and {{field}} placeholders): {', '.join(bad)}")
            continue
        rules[str(task_type)] = tuple(item.strip() for item in globs)
    return rules


def _lint_settings(raw: Any, problems: list[str]) -> tuple[set[str], dict[str, str], float]:
    from trefoil.brieflint import RULES  # brieflint imports this module

    known = {rule.id for rule in RULES}
    if not isinstance(raw, Mapping):
        problems.append("[seats.lint] must be a table")
        return set(), {}, DEFAULT_ALLOWLIST_WIDTH
    for key in raw:
        if key not in {"disabled", "severity", "allowlist_width"}:
            problems.append(f"[seats.lint] unknown key {key!r}")
    width = raw.get("allowlist_width", DEFAULT_ALLOWLIST_WIDTH)
    if isinstance(width, bool) or not isinstance(width, (int, float)) or not math.isfinite(width) or width < 0:
        problems.append("[seats.lint] allowlist_width must be a number, 0 or more (0 turns TF09 off)")
        width = DEFAULT_ALLOWLIST_WIDTH
    disabled = raw.get("disabled", [])
    if not isinstance(disabled, list) or not all(isinstance(item, str) for item in disabled):
        problems.append("[seats.lint] disabled must be a list of rule ids")
        disabled = []
    unknown = [item for item in disabled if item not in known]
    if unknown:
        problems.append(f"[seats.lint] disabled names unknown rules: {', '.join(unknown)}")
    severity = raw.get("severity", {})
    if not isinstance(severity, Mapping):
        problems.append("[seats.lint] severity must be a table of rule id = \"error\" | \"warn\"")
        severity = {}
    result: dict[str, str] = {}
    for rule_id, level in severity.items():
        if rule_id not in known:
            problems.append(f"[seats.lint] severity names an unknown rule {rule_id!r}")
        elif level not in ("error", "warn"):
            problems.append(f"[seats.lint] severity of {rule_id} must be \"error\" or \"warn\"")
        else:
            result[rule_id] = level
    return {item for item in disabled if item in known}, result, float(width)


def _hard_limits(policy_table: Any, problems: list[str]) -> tuple[HardLimit, ...]:
    if not isinstance(policy_table, Mapping):
        problems.append("[policy] must be a table")
        return ()
    for key in policy_table:
        if key != "hard_limits":
            problems.append(f"[policy] unknown key {key!r}")
    raw = policy_table.get("hard_limits", [])
    if not isinstance(raw, list):
        problems.append("[policy] hard_limits must be a list of texts or tables {name, text, patterns}")
        return ()
    limits: list[HardLimit] = []
    names: set[str] = set()
    for index, item in enumerate(raw, start=1):
        where = f"[policy] hard_limits[{index}]"
        name, patterns = f"limit-{index}", []
        if isinstance(item, str):
            text = item
        elif isinstance(item, Mapping):
            for key in item:
                if key not in {"name", "text", "patterns"}:
                    problems.append(f"{where} unknown key {key!r}")
            text = item.get("text")
            name = item.get("name", name)
            if not isinstance(name, str) or not _NAME.fullmatch(name.strip()):
                problems.append(f"{where} name must be letters, digits, '.', '_' or '-'")
                name = f"limit-{index}"
            patterns = item.get("patterns", [])
            if isinstance(patterns, str):
                patterns = [patterns]
            if not isinstance(patterns, list) or not all(isinstance(p, str) and p for p in patterns):
                problems.append(f"{where} patterns must be a list of regular expressions")
                patterns = []
            for pattern in patterns:
                try:
                    re.compile(pattern)
                except re.error as exc:
                    problems.append(f"{where} pattern {pattern!r} is not a valid regular expression: {exc}")
        else:
            problems.append(f"{where} must be a text or a table {{name, text, patterns}}")
            continue
        if not isinstance(text, str) or not text.strip():
            problems.append(f"{where} needs the limit text")
            continue
        name = name.strip()
        if name in names:
            problems.append(f"{where} repeats the name {name!r}")
            continue
        names.add(name)
        limits.append(HardLimit(name=name, text=" ".join(text.split()), patterns=tuple(patterns)))
    return tuple(limits)


# -- templates -----------------------------------------------------------------------------


def template_dirs(settings: SeatsConfig | None = None) -> list[Path]:
    """Where ``<seat>.md`` is looked up, in order: ``[seats] templates_dir``, ``<root>/seats``,
    the templates packaged with Trefoil, and the ``seats/`` folder of a source checkout."""
    settings = settings or SeatsConfig()
    dirs: list[Path] = []
    root = settings.root
    if settings.templates_dir:
        configured = Path(settings.templates_dir)
        dirs.append(configured if configured.is_absolute() or root is None else root / configured)
    if root is not None:
        dirs.append(root / "seats")
    dirs.append(Path(__file__).resolve().parent / "seats")  # packaged copy, when the wheel includes one
    dirs.append(_REPO_SEATS)
    unique: list[Path] = []
    for item in dirs:
        if item not in unique:
            unique.append(item)
    return unique


def load_template(seat: str, settings: SeatsConfig | None = None) -> tuple[str, Path]:
    """The template text for ``seat`` and the file it came from. Raises ``SeatError``."""
    _check_seat(seat)
    settings = settings or SeatsConfig()
    candidates: list[Path] = []
    own = settings.seats.get(seat)
    if own and own.template:
        path = Path(own.template)
        candidates.append(path if path.is_absolute() or settings.root is None else settings.root / path)
    candidates.extend(folder / f"{seat}.md" for folder in template_dirs(settings))
    for path in candidates:
        if path.is_file():
            try:
                return path.read_text(encoding="utf-8-sig"), path
            except (OSError, UnicodeError) as exc:
                raise SeatError([f"cannot read the {seat} template {path}: {exc}"]) from exc
    raise SeatError([f"no {seat} template found; looked in: {', '.join(str(path) for path in candidates)}"])


def split_front_matter(text: str) -> tuple[dict[str, Any] | None, str, str]:
    """``(front matter, body, error)``. The front matter is ``None`` when there is none
    or it does not parse; ``error`` says why it does not parse."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    match = _FRONT_MATTER.match(text)
    if not match:
        return None, text, ""
    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        return None, text[match.end():], f"front matter is not valid YAML: {exc}"
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        return None, text[match.end():], "front matter must be a mapping of keys to values"
    return meta, text[match.end():], ""


def placeholders(template: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(required, optional)`` field names of a template, in order of appearance."""
    required: list[str] = []
    optional: list[str] = []
    for match in _PLACEHOLDER.finditer(_template_body(template)):
        target = optional if match.group(2) else required
        if match.group(1) not in target:
            target.append(match.group(1))
    return tuple(required), tuple(name for name in optional if name not in required)


def _template_body(template: str) -> str:
    _, body, _ = split_front_matter(template)
    cut = body.find(END_OF_TEMPLATE)
    return body if cut < 0 else body[:cut]


# -- rendering -----------------------------------------------------------------------------


def render(
    seat: str,
    fields: Mapping[str, Any],
    config: SeatsConfig | Config | None = None,
    *,
    template: str | None = None,
) -> str:
    """Fill the seat's template and return the brief. Raises ``SeatError`` listing every
    problem: missing required fields, unknown fields, a bad time box or writer kind."""
    _check_seat(seat)
    settings = _settings(config)
    if template is None:
        template, _ = load_template(seat, settings)
    problems: list[str] = []
    values = _normalize_fields(_with_analyses(fields), problems)

    time_box = values.get("time_box_minutes")
    if time_box is not None:
        number = _positive_minutes(time_box)
        if number is None:
            problems.append(f"time_box_minutes must be a positive whole number of minutes (got {time_box!r})")
        else:
            values["time_box_minutes"] = str(number)
    kind = values.get("kind")
    if seat == "writer" and isinstance(kind, str) and kind and kind not in WRITER_KINDS:
        problems.append(f"kind must be one of {', '.join(WRITER_KINDS)} for the writer seat (got {kind!r})")

    full = _template_body(template)
    body = _apply_when_blocks(full, values, problems)
    required, optional = placeholders(body)
    known = {match.group(1) for match in _PLACEHOLDER.finditer(full)} | set(METADATA_FIELDS)
    unknown = sorted(name for name in values if name not in known)
    if unknown:
        problems.append(f"unknown fields for the {seat} template: {', '.join(unknown)}")
    missing = [name for name in required if not _filled(values.get(name))]
    if missing:
        problems.append(f"the {seat} template needs: {', '.join(missing)}")
    if problems:
        raise SeatError(problems)

    lines: list[str] = []
    for line in body.split("\n"):
        if _COMMENT_LINE.match(line):
            continue
        filled = _fill_line(line, values)
        if filled is not None:
            lines.extend(filled)
    text = _tidy("\n".join(lines))

    if values.get("owner_authorization") and "owner_authorization" not in required + optional:
        text = inject_authorization(text, str(values["owner_authorization"]))
    text = text.rstrip("\n") + "\n\n" + hard_limits_block(settings.hard_limits)
    return _front_matter(seat, values, settings) + text


def _settings(config: SeatsConfig | Config | None) -> SeatsConfig:
    if config is None:
        return SeatsConfig()
    if isinstance(config, SeatsConfig):
        return config
    if isinstance(config, Config):
        return load_seats(config)
    raise TypeError(f"expected SeatsConfig or Config, got {type(config).__name__}")


def _check_seat(seat: str) -> None:
    if seat not in SEATS:
        raise SeatError([f"unknown seat {seat!r} (seats: {', '.join(SEATS)})"])


def _with_analyses(fields: Mapping[str, Any]) -> Mapping[str, Any]:
    """``analyses`` may be a mapping of lane name to that lane's judgment, analysis and
    breakdown; it becomes one ``## Analysis from <lane>`` section per lane, in the given order,
    right after the owner's words (``ownerwords.order``)."""
    if not isinstance(fields, Mapping) or not isinstance(fields.get("analyses"), Mapping):
        return fields
    parts = [f"{ANALYSIS_HEADING.format(lane=str(lane).strip())}\n{str(text or '').strip()}"
             for lane, text in fields["analyses"].items() if str(lane).strip()]
    return {**fields, "analyses": "\n\n".join(parts)}


def _normalize_fields(fields: Mapping[str, Any], problems: list[str]) -> dict[str, Any]:
    if not isinstance(fields, Mapping):
        raise SeatError(["fields must be a mapping of field names to values"])
    values: dict[str, Any] = {}
    for name, value in fields.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
            problems.append(f"field name {name!r} must be lower case letters, digits and '_'")
            continue
        if value is None:
            values[name] = ""
        elif isinstance(value, bool) or isinstance(value, Mapping):
            problems.append(f"field {name} must be text, a number or a list of texts")
        elif isinstance(value, (int, float)):
            values[name] = value
        elif isinstance(value, str):
            values[name] = value.strip()
        elif isinstance(value, (list, tuple)):
            items = [item for item in value if not (isinstance(item, str) and not item.strip())]
            if not all(isinstance(item, (str, int, float)) and not isinstance(item, bool) for item in items):
                problems.append(f"field {name} must be a list of texts")
                continue
            values[name] = tuple(str(item).strip() for item in items)
        else:
            problems.append(f"field {name} must be text, a number or a list of texts")
    return values


def _positive_minutes(value: Any) -> int | None:
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return int(math.ceil(value))


def _filled(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, tuple):
        return bool(value)
    return str(value).strip() != ""


def _apply_when_blocks(body: str, values: Mapping[str, Any], problems: list[str]) -> str:
    out: list[str] = []
    keep: bool | None = None  # None: outside a block
    for number, line in enumerate(body.split("\n"), start=1):
        start = _WHEN.match(line)
        if start:
            if keep is not None:
                problems.append(f"template line {number}: a 'when' block cannot start inside another")
            wanted = {item.strip() for item in start.group(2).split(",") if item.strip()}
            value = values.get(start.group(1))
            keep = isinstance(value, (str, int, float)) and str(value) in wanted
            continue
        if _END_WHEN.match(line):
            if keep is None:
                problems.append(f"template line {number}: 'end when' without a 'when'")
            keep = None
            continue
        if keep is None or keep:
            out.append(line)
    if keep is not None:
        problems.append("template: a 'when' block is not closed with <!-- end when -->")
    return "\n".join(out)


def _fill_line(line: str, values: Mapping[str, Any]) -> list[str] | None:
    """The rendered line(s), or ``None`` when the line is left out."""
    matches = list(_PLACEHOLDER.finditer(line))
    if not matches:
        return [line.replace("{{", "{").replace("}}", "}")]
    optional = [m for m in matches if m.group(2)]
    if optional and len(optional) == len(matches) and not any(_filled(values.get(m.group(1))) for m in optional):
        return None
    if len(matches) == 1:
        match = matches[0]
        value = values.get(match.group(1))
        prefix = line[: match.start()]
        if isinstance(value, tuple) and line[match.end():].strip() == "" and _LIST_PREFIX.match(prefix):
            bullet = prefix if prefix.strip() else prefix + "- "
            return [bullet + item for item in value]
    out = []
    last = 0
    for match in matches:
        out.append(line[last : match.start()])
        out.append(_inline(values.get(match.group(1))))
        last = match.end()
    out.append(line[last:])
    return ["".join(out).rstrip()]


def _inline(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, tuple):
        return "; ".join(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _tidy(text: str) -> str:
    """Drop headings left with no content, and runs of blank lines."""
    lines = text.split("\n")
    keep = [True] * len(lines)
    for index, line in enumerate(lines):
        heading = _HEADING.match(line)
        if not heading:
            continue
        level = len(heading.group(1))
        has_content = False
        for following in lines[index + 1:]:
            next_heading = _HEADING.match(following)
            if next_heading and len(next_heading.group(1)) <= level:
                break
            if following.strip() and not next_heading:
                has_content = True
                break
        keep[index] = has_content
    kept = [line for line, flag in zip(lines, keep) if flag]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip("\n")
    return text + "\n"


def _front_matter(seat: str, values: Mapping[str, Any], settings: SeatsConfig) -> str:
    meta: dict[str, Any] = {}
    if values.get("brief_id"):
        meta["brief"] = values["brief_id"]
    if _filled(values.get("version")):
        meta["version"] = values["version"]
    meta["seat"] = seat
    lane = values.get("lane") or settings.lane_for(seat)
    if lane:
        meta["lane"] = lane
    for key in ("vendor", "task_type", "category", "kind", "subject", "mode"):
        if _filled(values.get(key)):
            meta[key] = values[key]
    if values.get("owner_request") or values.get("origin"):
        meta["origin"] = values.get("origin") or "owner"
    if _filled(values.get("owner_request")):
        meta["owner_words"] = fingerprint(str(values["owner_request"]))  # checked at every release (D49)
    if _filled(values.get("siblings")):
        siblings = values["siblings"]
        meta["siblings"] = list(siblings) if isinstance(siblings, tuple) else siblings
    if _filled(values.get("time_box_minutes")):
        meta["time_box_minutes"] = int(values["time_box_minutes"])
    meta["limits"] = f"sha256:{settings.limits_hash}"
    dumped = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=False, width=1000)
    return "---\n" + dumped + "---\n"


# -- hard limits and the authorization line -------------------------------------------------


def limits_hash(limits: Iterable[HardLimit]) -> str:
    """A short SHA-256 of the limit texts, in order; it changes whenever a limit does."""
    joined = "\n".join(limit.text for limit in limits)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def hard_limits_block(limits: Iterable[HardLimit]) -> str:
    """The block appended to every brief, ending with a marker that carries the limits' hash."""
    limits = tuple(limits)
    lines = [HARD_LIMITS_HEADING]
    if limits:
        lines.append(
            "Set by the owner for every seat and every lane; no handoff or reroute changes them. "
            "If one of them stops part of this task, leave that part out, name the limit and say so in your report."
        )
        lines.extend(f"- {limit.text}" for limit in limits)
    else:
        lines.append("The owner has set no hard limits for this project.")
    lines.append(f"<!-- hard-limits sha256:{limits_hash(limits)} -->")
    return "\n".join(lines) + "\n"


def ensure_hard_limits(brief: str, limits: Iterable[HardLimit]) -> str:
    """``brief`` with the current hard-limits block: a block written by ``hard_limits_block``
    is replaced, and one is appended when there is none."""
    block = hard_limits_block(limits)
    lines = brief.replace("\r\n", "\n").split("\n")
    start = next((i for i, line in enumerate(lines) if line.strip().lower() == HARD_LIMITS_HEADING.lower()), None)
    if start is None:
        return brief.rstrip("\n") + "\n\n" + block
    end = next((i for i in range(start + 1, len(lines)) if LIMITS_MARKER.search(lines[i])), None)
    if end is None:  # a hand-written block: it runs to the next heading of its level or above
        following = (i for i in range(start + 1, len(lines)) if (h := _HEADING.match(lines[i])) and len(h.group(1)) <= 2)
        end = next(following, len(lines)) - 1
    return "\n".join([*lines[:start], *block.rstrip("\n").split("\n"), *lines[end + 1:]]).rstrip("\n") + "\n"


def inject_authorization(brief: str, authorization: str | None) -> str:
    """Put ``Owner authorization: ...`` on the first line of the brief body (after any front
    matter), replacing an existing authorization line. Empty authorization: unchanged."""
    authorization = " ".join((authorization or "").split())
    if not authorization:
        return brief
    text = brief.replace("\r\n", "\n")
    match = _FRONT_MATTER.match(text.lstrip("﻿"))
    head, body = (text[: match.end()], text[match.end():]) if match else ("", text)
    kept = [line for line in body.split("\n") if not line.strip().startswith(AUTHORIZATION_LABEL)]
    body = "\n".join(kept).lstrip("\n")
    if head and not head.endswith("\n"):
        head += "\n"
    return f"{head}{AUTHORIZATION_LABEL} {authorization}\n\n{body}"


# -- cards ---------------------------------------------------------------------------------------


def card_fields(card: TaskCard) -> dict[str, Any]:
    """Template fields a task card already gives: goal, acceptance (its evidence checks),
    time box, lane, task type, category, owner authorization and the body as context.
    Add ``title``, ``why``, ``your_call`` (and ``ask_first`` for the executor) yourself."""
    fields: dict[str, Any] = {
        "goal": card.goal,
        "acceptance": [check.describe() for check in card.done_when],
        "lane": card.lane,
        "task_type": card.task_type,
    }
    minutes = card.time_box_minutes or card.quota.max_minutes
    if minutes:
        fields["time_box_minutes"] = int(math.ceil(minutes))
    if card.category:
        fields["category"] = card.category
    if card.owner_authorization:
        fields["owner_authorization"] = card.owner_authorization
    if card.body:
        fields["context"] = card.body
    return fields
