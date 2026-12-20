"""Brief lint: checks a seat brief before it is submitted.

``lint(brief_text, folder_listing, config)`` returns every ``LintIssue`` found; a brief
with an ``error`` should not be submitted. The rules, their reasons and the ones left to
review are listed in ``seats/LINT.md``. Rule ids ``BLnn`` follow the prompting research
behind the seat templates; ``TFnn`` are Trefoil's own (paths, context sources, opposite
rules, the owner's verbatim request, reference roles, unsourced conditions, placeholders).

Everything here is text matching on the brief plus a folder listing. Nothing is run,
and nothing is read from disk except by ``listing``.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trefoil import guards, hygiene
from trefoil.cards import done_paths
from trefoil.config import ADAPTER_KINDS, Config
from trefoil.gate import glob_to_regex
from trefoil.gitutil import project_files
from trefoil.seats import (
    LIMITS_MARKER,
    SEATS,
    SeatsConfig,
    limits_hash,
    load_seats,
    split_front_matter,
)

__all__ = [
    "KNOWN_OUTPUTS", "RULES", "SEVERITIES", "Brief", "LintIssue", "LintRule", "Section", "errors", "has_errors",
    "lint", "listing", "parse_brief", "referenced_paths", "render_issues", "warnings",
]  # fmt: skip

SEVERITIES = ("error", "warn")
# Files a brief asks the seat to write; they need not exist before the run.
KNOWN_OUTPUTS = frozenset({
    "preflight.md", "report.md", "done.txt", "needs_lead.md", "blocked.md", "declines.md", "report.json", "review.md",
})  # fmt: skip
_IGNORE = (".git", ".trefoil", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache")


@dataclass(frozen=True)
class LintRule:
    id: str
    severity: str  # the default; [seats.lint] severity can change it
    title: str


RULES: tuple[LintRule, ...] = (
    LintRule("BL01", "error", "the front matter parses, names a known seat and a positive whole time_box_minutes"),
    LintRule("BL02", "error", "Goal, Why and Done when are present (Context, Constraints and Report per seat: warn)"),
    LintRule("BL03", "error", "the hard-limits block is attached, complete and current"),
    LintRule("BL05", "error", "every Done item is checkable: a command, a path, a number with a comparator, or a reference"),
    LintRule("BL06", "error", "no score targets or effort-only bars in Done"),
    LintRule("BL07", "error", "a time box is given as a duration from the run's start, not a clock time or date"),
    LintRule("BL08", "warn", "the time box says what to deliver at the box (partial delivery)"),
    LintRule("BL09", "error", "no UPDATE/ADDENDUM/OVERRIDE blocks or 'ignore the above'; issue a new version instead"),
    LintRule("BL10", "error", "no request for a self-score next to 'no self-score'"),
    LintRule("BL11", "warn", "an executor brief says the seat does not push"),
    LintRule("BL13", "error", "executor and writer briefs name a blocker exit (NEEDS_LEAD.md, blocked: ...)"),
    LintRule("BL14", "error", "Your call gives room for the seat's own judgment (and, for the executor, what to ask first)"),
    LintRule("BL15", "error", "Codex/GPT executor briefs do not ask for a preamble, a plan first or status updates"),
    LintRule("BL18", "error", "Gemini briefs set no sampling parameters (temperature, top_p, top_k)"),
    LintRule("BL19", "error", "a Gemini persona or role comes with a precedence that starts with the hard limits"),
    LintRule("BL21", "error", "writer copy briefs name a facts source"),
    LintRule("BL22", "error", "no secrets (API keys, tokens, private keys) in the brief"),
    LintRule("BL23", "warn", "no more than three shouted words (CRITICAL, MUST, NEVER ...) and no '!!'"),
    LintRule("BL24", "warn", "a never/always bullet outside the hard limits gives its reason"),
    LintRule("BL25", "warn", "no blanket 'always ask' rules"),
    LintRule("BL26", "warn", "no maximal-thoroughness wording ('be thorough', 'exhaustive', \"don't stop\")"),
    LintRule("BL27", "warn", "a Goal that says every/all/whole is bounded by a number or an item list"),
    LintRule("BL28", "warn", "Why carries evidence: a number, a path, a quote or an issue id"),
    LintRule("BL29", "warn", "aesthetic Done items name a reference or the defects to fix"),
    LintRule("BL31", "warn", "every sibling brief in the front matter is named in Context"),
    LintRule("BL32", "warn", "the Report section has the fixed handoff shape"),
    LintRule("BL33", "warn", "an executor brief states what is out of scope, or 'exactly and only'"),
    LintRule("BL34", "warn", "a Gemini brief uses one delimiter style and ends with the task"),
    LintRule("BL35", "warn", "a Gemini brief does not ask for visible step-by-step reasoning"),
    LintRule("BL37", "warn", "date-sensitive work states today's date"),
    LintRule("BL38", "warn", "no known conflicting instruction pairs (concise vs exhaustive, don't ask vs always ask ...)"),
    LintRule("BL39", "warn", "a numbered step list longer than five has checkable steps"),
    LintRule("BL40", "warn", "a rule audit allows 'no conflict found', quotes both rules and lists unopened files"),
    LintRule("TF01", "error", "paths the brief reads from exist in the folder listing"),
    LintRule("TF02", "error", "the brief cites the context sources its task type requires ([seats.context_rules])"),
    LintRule("TF03", "error", "no two rules in the brief say opposite things about the same subject"),
    LintRule("TF04", "error", "a brief from an owner request carries the request verbatim"),
    LintRule("TF05", "warn", "reference images are tagged as inspiration or spec"),
    LintRule("TF06", "warn", "conditional skips and fallbacks cite the decision they come from"),
    LintRule("TF07", "error", "no template placeholders are left unfilled"),
    LintRule("TF08", "error", "every file the brief writes or its done criteria need is inside the write list"),
    LintRule("TF09", "warn", "the write list is not much wider than the files the brief names ([seats.lint] allowlist_width)"),
)
_RULES = {rule.id: rule for rule in RULES}


@dataclass(frozen=True)
class LintIssue:
    id: str
    severity: str  # error | warn
    message: str
    line: int = 0  # 1-based line in the brief, 0 when the issue is about the whole brief

    def describe(self) -> str:
        where = f" (line {self.line})" if self.line else ""
        return f"{self.severity} {self.id}{where}: {self.message}"

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "severity": self.severity, "message": self.message, "line": self.line}


def errors(issues: Iterable[LintIssue]) -> list[LintIssue]:
    return [issue for issue in issues if issue.severity == "error"]


def warnings(issues: Iterable[LintIssue]) -> list[LintIssue]:
    return [issue for issue in issues if issue.severity == "warn"]


def has_errors(issues: Iterable[LintIssue]) -> bool:
    return bool(errors(issues))


def render_issues(issues: Sequence[LintIssue]) -> str:
    if not issues:
        return "brief lint: no issues"
    counts = f"{len(errors(issues))} error(s), {len(warnings(issues))} warning(s)"
    return "\n".join([f"brief lint: {counts}", *("  " + issue.describe() for issue in issues)])


# -- parsing ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Section:
    key: str  # canonical name (goal, why, acceptance ...) or "" for other headings
    title: str
    line: int  # 1-based line of the heading, tag or label
    text: str
    first: int  # 0-based index of the first content line
    last: int  # 0-based index after the last content line


@dataclass(frozen=True)
class Brief:
    meta: Mapping[str, Any]
    meta_error: str
    lines: tuple[str, ...]  # the whole brief, front matter included
    body_start: int  # 0-based index of the first body line
    sections: tuple[Section, ...]
    fenced: frozenset[int] = field(default_factory=frozenset)  # 0-based indexes of fenced code lines

    def all(self, key: str) -> list[Section]:
        return [section for section in self.sections if section.key == key]

    def has(self, key: str) -> bool:
        return any(section.text.strip() for section in self.all(key)) or _meta_text(self.meta, key) != ""

    def text(self, key: str) -> str:
        parts = [_meta_text(self.meta, key)] + [section.text for section in self.all(key)]
        return "\n".join(part for part in parts if part.strip())

    def ranges(self, *keys: str) -> list[tuple[int, int]]:
        return [(section.first, section.last) for section in self.sections if section.key in keys]


_SECTION_NAMES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("hard_limits", ("hard limits", "hard-limits", "硬性限制", "红线")),
    ("goal", ("goal", "objective", "目标")),
    ("why", ("why", "background", "motivation", "reason", "原因", "背景")),
    ("context", ("context", "inputs", "read first", "上下文")),
    ("constraints", ("constraints", "scope", "约束", "范围")),
    ("acceptance", ("done when", "done", "acceptance", "definition of done", "验收", "完成标准")),
    ("your_call", ("your call", "room for judgment", "room for judgement", "judgment", "judgement", "decision rules", "自主判断")),
    ("time_box", ("time box", "timebox", "time-box", "时间盒", "时限")),
    ("report", ("report", "output format", "汇报", "报告")),
    ("push_back", ("push back", "pushback")),
    ("declining", ("declining", "declines", "if you will not")),
    ("preflight", ("before you start", "preflight")),
)
_TAG_KEYS = {
    "goal": "goal", "why": "why", "context": "context", "read_only_inputs": "context", "facts_source": "context",
    "world_state": "context", "audience": "context", "constraints": "constraints", "scope": "constraints",
    "acceptance": "acceptance", "your_call": "your_call", "output_format": "report", "hard_limits": "hard_limits",
    "task": "task", "role": "role", "persona": "persona", "precedence": "precedence", "evidence_rules": "evidence_rules",
}  # fmt: skip
_META_KEYS = {"goal": ("goal",), "why": ("why",), "acceptance": ("done_when", "acceptance"),
              "time_box": ("time_box_minutes", "time_box_min", "time_box")}
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_LABEL = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*|__)?(goal|why|done when|acceptance(?: criteria)?|time[ -]?box|your call|context|constraints)"
    r"(?:\*\*|__)?\s*[:：]\s*(.*)$",
    re.IGNORECASE,
)
_TAG = re.compile(r"<([a-z_]+)(?:\s[^>]*)?>(.*?)</\1>", re.DOTALL)
_LIST_ITEM = re.compile(r"^(\s*)(?:[-*+]|(\d+)[.)])\s+(?:\[[ xX]\]\s+)?(.*)$")


def parse_brief(text: str) -> Brief:
    """Split a brief into front matter and sections (Markdown headings, XML tags and
    ``Label: text`` lines are all read as sections)."""
    text = (text or "").lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    meta, _, meta_error = split_front_matter(text)
    body_start = 0
    if lines and lines[0].strip() == "---":
        closing = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if closing is not None:
            body_start = closing + 1
    fenced: set[int] = set()
    inside = False
    for index in range(body_start, len(lines)):
        if _FENCE.match(lines[index]):
            fenced.add(index)
            inside = not inside
        elif inside:
            fenced.add(index)

    sections: list[Section] = []
    headings = [(i, _HEADING.match(lines[i])) for i in range(body_start, len(lines)) if i not in fenced]
    headings = [(i, m) for i, m in headings if m]
    for position, (index, match) in enumerate(headings):
        level = len(match.group(1))
        end = next((j for j, other in headings[position + 1:] if len(other.group(1)) <= level), len(lines))
        title = match.group(2)
        body = [lines[j] for j in range(index + 1, end) if j not in fenced]
        is_title = level == 1 and any(j < end for j, _ in headings[position + 1:])  # "# Title" above "## Goal" ...
        key = "" if is_title else _canonical(title)
        sections.append(Section(key, title.strip(), index + 1, "\n".join(body).strip(), index + 1, end))

    body_text = "\n".join(lines[body_start:])
    for match in _TAG.finditer(body_text):
        key = _TAG_KEYS.get(match.group(1).lower())
        if key is None:
            continue
        first = body_start + body_text.count("\n", 0, match.start())
        last = body_start + body_text.count("\n", 0, match.end()) + 1
        sections.append(Section(key, match.group(1), first + 1, match.group(2).strip(), first, last))

    for index in range(body_start, len(lines)):
        if index in fenced:
            continue
        match = _LABEL.match(lines[index])
        if not match:
            continue
        parts = [match.group(2)]
        end = index + 1
        while end < len(lines) and lines[end].strip() and not _HEADING.match(lines[end]) and not _LABEL.match(lines[end]):
            parts.append(lines[end])
            end += 1
        sections.append(Section(_canonical(match.group(1)), match.group(1), index + 1, "\n".join(parts).strip(), index, end))

    return Brief(
        meta=meta or {}, meta_error=meta_error, lines=tuple(lines), body_start=body_start,
        sections=tuple(sections), fenced=frozenset(fenced),
    )  # fmt: skip


def _canonical(title: str) -> str:
    name = re.sub(r"[*_`#]", "", title).strip().lower()
    name = re.sub(r"^\d+[.)]\s*", "", name)
    name = " ".join(name.split())
    for key, names in _SECTION_NAMES:
        if any(name == item or name.startswith(item + " ") or name.startswith(item + "(") or
               (not item.isascii() and name.startswith(item)) for item in names):
            return key
    if "time box" in name or "timebox" in name:
        return "time_box"
    return ""


def _meta_text(meta: Mapping[str, Any], key: str) -> str:
    for name in _META_KEYS.get(key, ()):
        value = meta.get(name)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, list):
            return "\n".join(f"- {item}" for item in value if isinstance(item, (str, int, float)))
        if isinstance(value, (str, int, float)):
            return str(value)
    return ""


# -- paths ----------------------------------------------------------------------------------

_KNOWN_EXTENSIONS = frozenset("""
md txt rst py pyi json jsonl yaml yml toml ini cfg conf lock csv tsv log xml html htm css scss js mjs cjs ts tsx jsx
sh ps1 psm1 bat cmd sql rs go c h cc cpp hpp cs java kt swift lua rb php ipynb pdf docx xlsx pptx zip
png jpg jpeg webp gif bmp tga tif tiff exr hdr psd svg ico glb gltf fbx obj blend usd usda usdz uasset umap
wav mp3 ogg flac mp4 mov webm mkv
""".split())  # fmt: skip
_IMAGE_EXTENSIONS = frozenset("png jpg jpeg webp gif bmp tga tif tiff exr hdr psd".split())
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_WORD = re.compile(r"[^\s`'\"()\[\]{}<>,;，。；：（）「」|]+")
_EXTENSION = re.compile(r"\.([A-Za-z][A-Za-z0-9]{0,7})$")
_ROOTED = re.compile(r"^(?:[A-Za-z]:[\\/]|\.{1,2}[\\/]|~[\\/]|[\\/])")


def referenced_paths(text: str) -> list[tuple[int, str]]:
    """``(line, path)`` for every path the text mentions: a code span without spaces that
    holds a separator or a known file extension, or a word with a separator that ends in a
    known extension or a separator, starts at a root, or holds two or more separators."""
    found: list[tuple[int, str]] = []
    inside = False
    for number, line in enumerate((text or "").replace("\r\n", "\n").split("\n"), start=1):
        if _FENCE.match(line):
            inside = not inside
            continue
        if inside:
            continue
        spans = [(m.start(), m.end()) for m in _CODE_SPAN.finditer(line)]
        for match in _CODE_SPAN.finditer(line):
            token = match.group(1).strip()
            if " " in token or not _plausible(token):
                continue
            if "/" in token or "\\" in token or _known_extension(token):
                found.append((number, _clean(token)))
        for match in _WORD.finditer(line):
            if any(start <= match.start() < end for start, end in spans):
                continue
            word = match.group(0).rstrip(".:!?")
            if not ("/" in word or "\\" in word) or not _plausible(word):
                continue
            separators = len(re.findall(r"[\\/]", word.rstrip("/\\")))
            if _ROOTED.match(word) or separators >= 2 or word.endswith(("/", "\\")) or _known_extension(word):
                found.append((number, _clean(word)))
    return found


def _plausible(token: str) -> bool:
    if "://" in token or token.startswith(("@", "-", "$")) or re.search(r"[{}<>%$=]", token):
        return False
    return not re.fullmatch(r"[\d/\\.:-]+", token)  # dates, ratios and numbers


def _known_extension(token: str) -> bool:
    match = _EXTENSION.search(token.rstrip("/\\"))
    return bool(match and match.group(1).lower() in _KNOWN_EXTENSIONS)


def _clean(path: str) -> str:
    path = path.replace("\\", "/")
    path = re.sub(r"(?::\d+){1,2}$|#L\d+(?:-L?\d+)?$", "", path)
    while path.startswith("./"):
        path = path[2:]
    return path.rstrip("/") or path


def listing(folder: Path) -> tuple[str, ...]:
    """Files under ``folder`` as POSIX paths relative to it, for ``lint``'s folder listing
    (git's view when the folder is a repository, else a walk; state and tool folders are skipped)."""
    return tuple(project_files(Path(folder), _IGNORE))


class _Listing:
    def __init__(self, entries: Iterable[str]):
        self.files: list[str] = []
        self.known: set[str] = set()
        for entry in entries:
            path = _clean(str(entry)).casefold()
            if not path:
                continue
            self.files.append(path)
            self.known.add(path)
            parts = path.split("/")
            for size in range(1, len(parts)):
                self.known.add("/".join(parts[:size]))

    def exists(self, path: str) -> bool:
        path = path.casefold()
        if any(char in path for char in "*?["):
            regex = glob_to_regex(path)
            return any(regex.fullmatch(name) for name in self.files)
        return path in self.known

    def matching(self, pattern: str) -> list[str]:
        regex = glob_to_regex(pattern.casefold())
        return [name for name in self.files if regex.fullmatch(name)]


# -- the linter -------------------------------------------------------------------------------


def lint(
    brief_text: str,
    folder_listing: Iterable[str] | Path | None = None,
    config: SeatsConfig | Config | None = None,
    *,
    seat: str | None = None,
    task_type: str | None = None,
    fields: Mapping[str, Any] | None = None,
    root: Path | None = None,
    allowed_writes: Iterable[str] | None = None,
    task_folder: str = "",
) -> list[LintIssue]:
    """Lint a brief. ``folder_listing`` holds the paths the brief's relative paths resolve
    against (``None`` skips the path checks; a folder is listed with ``listing``).
    ``seat``, ``task_type`` and ``fields`` (for example ``subject``) override the brief's
    front matter. ``root`` lets absolute paths under it be checked against the listing.
    ``allowed_writes`` is the task's write list (globs, as in ``ALLOWED_WRITES.txt``; an
    ``allowed_writes`` list in the front matter wins) and ``task_folder`` the task's own
    folder, which a job may always write; without a write list TF08 and TF09 are skipped."""
    settings = _settings(config)
    if isinstance(folder_listing, Path):
        folder_listing = listing(folder_listing)
    state = _State(
        brief=parse_brief(brief_text),
        listing=None if folder_listing is None else _Listing(folder_listing),
        settings=settings,
        config=config if isinstance(config, Config) else None,
        overrides=dict(fields or {}),
        root=Path(root) if root is not None else (settings.root if settings.root is not None else None),
        allowed_writes=None if allowed_writes is None else tuple(str(item) for item in allowed_writes if str(item).strip()),
        task_folder=task_folder,
    )
    if seat is not None:
        state.overrides["seat"] = seat
    if task_type is not None:
        state.overrides["task_type"] = task_type
    for check in _CHECKS:
        check(state)
    return [issue for issue in state.issues if issue.id not in settings.lint_disabled]


def _settings(config: SeatsConfig | Config | None) -> SeatsConfig:
    if config is None:
        return SeatsConfig()
    if isinstance(config, SeatsConfig):
        return config
    if isinstance(config, Config):
        return load_seats(config)
    raise TypeError(f"expected SeatsConfig or Config, got {type(config).__name__}")


@dataclass
class _State:
    brief: Brief
    listing: _Listing | None
    settings: SeatsConfig
    config: Config | None
    overrides: dict[str, Any]
    root: Path | None
    allowed_writes: tuple[str, ...] | None = None
    task_folder: str = ""
    issues: list[LintIssue] = field(default_factory=list)
    _masked: list[str] | None = None

    def add(self, rule_id: str, message: str, line: int = 0, severity: str | None = None) -> None:
        level = self.settings.lint_severity.get(rule_id) or severity or _RULES[rule_id].severity
        self.issues.append(LintIssue(rule_id, level, message, line))

    def value(self, key: str) -> Any:
        if key in self.overrides and self.overrides[key] not in (None, ""):
            return self.overrides[key]
        return self.brief.meta.get(key)

    @property
    def seat(self) -> str:
        value = self.value("seat")
        return value if isinstance(value, str) else ""

    @property
    def kind(self) -> str:
        value = self.value("kind")
        return value.strip().lower() if isinstance(value, str) else ""

    @property
    def vendor(self) -> str:
        vendor = self.value("vendor")
        if isinstance(vendor, str) and vendor.strip():
            return vendor.strip().lower()
        lane = self.value("lane")
        if not isinstance(lane, str):
            return ""
        if self.config is not None and self.config.lane(lane) is not None:
            return self.config.lane(lane).adapter
        return lane if lane in ADAPTER_KINDS else ""

    @property
    def masked(self) -> list[str]:
        """Body lines with fenced code, HTML comments and the hard-limits block blanked, and
        inline code removed: the prose the style rules read. Line numbers are kept."""
        if self._masked is None:
            brief = self.brief
            blank = set(range(brief.body_start)) | set(brief.fenced)
            for first, last in brief.ranges("hard_limits"):
                blank.update(range(max(first - 1, 0), last))
            masked = []
            for index, line in enumerate(brief.lines):
                if index in blank or re.match(r"^\s*<!--.*-->\s*$", line):
                    masked.append("")
                else:
                    masked.append(_CODE_SPAN.sub(" ", line))
            self._masked = masked
        return self._masked

    def prose(self) -> str:
        return "\n".join(self.masked)

    def body(self) -> str:
        return "\n".join(self.brief.lines[self.brief.body_start:])


def _items(text: str) -> list[str]:
    """List items (with their continuation lines); without a list, the non-empty lines
    split at semicolons."""
    items: list[str] = []
    current: list[str] | None = None
    for line in text.split("\n"):
        match = _LIST_ITEM.match(line)
        if match:
            if current is not None:
                items.append(" ".join(current))
            current = [match.group(3).strip()]
        elif current is not None and line.strip() and line.startswith((" ", "\t")):
            current.append(line.strip())
        elif current is not None:
            items.append(" ".join(current))
            current = None
    if current is not None:
        items.append(" ".join(current))
    if items:
        return [item for item in items if item]
    return [part.strip() for line in text.split("\n") for part in line.split(";") if part.strip()]


def _clip(text: str, width: int = 70) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


# -- checks -----------------------------------------------------------------------------------


def _bl01_front_matter(state: _State) -> None:
    brief = state.brief
    if brief.meta_error:
        state.add("BL01", brief.meta_error, 1)
    seat = state.value("seat")
    if seat is not None and seat not in SEATS:
        state.add("BL01", f"seat {seat!r} is not one of {', '.join(SEATS)}", 1)
    minutes = state.value("time_box_minutes")
    if minutes is not None and (isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0):
        state.add("BL01", f"time_box_minutes must be a positive whole number of minutes (got {minutes!r})", 1)


_SEAT_SECTIONS = {
    "commander": ("context", "report"),
    "executor": ("context", "constraints", "report"),
    "writer": ("context", "report"),
}
_SECTION_LABELS = {"goal": "Goal", "why": "Why", "acceptance": "Done when", "context": "Context",
                   "constraints": "Constraints", "report": "Report"}


def _bl02_sections(state: _State) -> None:
    for key in ("goal", "why", "acceptance"):
        if not state.brief.has(key):
            state.add("BL02", f"no {_SECTION_LABELS[key]} section; every brief needs a goal, the reason and checkable acceptance")
    for key in _SEAT_SECTIONS.get(state.seat, ()):
        if not state.brief.has(key):
            state.add("BL02", f"no {_SECTION_LABELS[key]} section, which {state.seat} briefs carry", severity="warn")


def _bl03_hard_limits(state: _State) -> None:
    limits = state.settings.hard_limits
    if not limits:
        return
    brief = state.brief
    blocks = [section.text for section in brief.all("hard_limits")]
    marker = next((LIMITS_MARKER.search(line) for line in brief.lines if LIMITS_MARKER.search(line)), None)
    if not blocks and marker is None:
        state.add("BL03", f"no hard-limits block; the owner's {len(limits)} hard limit(s) travel with every brief "
                          f"(render it with seats.render, or append seats.hard_limits_block)")
        return
    block = " ".join(" ".join(blocks).split())
    missing = [limit.name for limit in limits if limit.text not in block]
    if missing:
        state.add("BL03", f"the hard-limits block leaves out: {', '.join(missing)}")
    current = limits_hash(limits)
    if marker is not None and marker.group(1) != current:
        state.add("BL03", f"the hard-limits block is from another policy version (sha256:{marker.group(1)}, current sha256:{current})")


_CHECKABLE = re.compile(
    r"`[^`\n]+`"
    r"|(?:≤|≥|<=|>=|==|=|<|>)\s*-?\d"
    r"|\b(?:at least|at most|no more than|no fewer than|fewer than|less than|more than|up to|exactly|under|over|within|below|above)\s+-?\d"
    r"|\b\d+(?:\.\d+)?\s*(?:-|–|to)\s*\d+"
    r"|\bexit(?:s|ed)?\s+(?:with\s+)?(?:code\s+|status\s+)?0\b"
    r"|\b0\s+(?:hits?|errors?|failures?|warnings?|claims?|breaches|issues|findings|regressions?|diffs?)\b"
    r"|\b(?:reference|fixed|repro)\s*:"
    r"|#\d+"
    r"|\b\d+(?:\.\d+)?\s*(?:%|ms|s|seconds?|minutes?|min|mb|gb|kb|words?|items?|lines?|files?|tests?|bullets?|fps|px)\b",
    re.IGNORECASE,
)


def _checkable(item: str) -> bool:
    return bool(_CHECKABLE.search(item) or referenced_paths(item))


def _bl05_checkable_done(state: _State) -> None:
    for section in state.brief.all("acceptance"):
        for item in _items(section.text):
            if not _checkable(item):
                state.add("BL05", f"Done item {_clip(item)!r} has nothing another person can check "
                                  f"(a command in backticks, a path, a number with a comparator, or 'reference:')", section.line)
    meta_done = _meta_text(state.brief.meta, "acceptance")
    for item in _items(meta_done):
        if not _checkable(item):
            state.add("BL05", f"Done item {_clip(item)!r} in the front matter has nothing another person can check", 1)


_SCORE_TARGET = re.compile(
    r"\b\d+(?:\.\d+)?\s*/\s*10\b|\bscore\s*(?:≥|>=|>|of at least|at least)|\b(?:lead|commander|owner|reviewer)['’]s eye\b"
    r"|\bto (?:their|your|its) best\b|\bas good as possible\b|打分(?:达到|不低于)|满分",
    re.IGNORECASE,
)


def _bl06_score_target(state: _State) -> None:
    for section in state.brief.all("acceptance"):
        match = _SCORE_TARGET.search(section.text)
        if match:
            state.add("BL06", f"Done uses a score target or effort-only bar ({match.group(0)!r}); "
                              f"name the defects to fix or a reference to match instead", section.line)


_ABSOLUTE_TIME = re.compile(
    r"(?<![\d:：])(?:[01]?\d|2[0-3])\s*[:：]\s*[0-5]\d(?!\d)|\b\d{4}-\d{1,2}-\d{1,2}\b"
    r"|(?<![\w.])\d{1,2}(?:[:.][0-5]\d)?\s*(?:a\.?m\.?|p\.?m\.?)(?![a-z])"
    r"|\b(?:tonight|tomorrow|by morning|until midnight|by midnight|eod|end of (?:the )?day|from now)\b"
    r"|今晚|明天|明早|午夜|凌晨|\d{1,2}\s*点",
    re.IGNORECASE,
)
_RELATIVE_ANCHOR = re.compile(r"\bfrom\b[^.\n]{0,40}\bstart|\bafter\b[^.\n]{0,25}\bstarts?\b|从[^。\n]{0,12}开始|开始(?:后|起)",
                              re.IGNORECASE)
_TIME_BOX_WORDS = re.compile(r"\btime[\s_-]?box(?:ed)?\b|时间盒|时限", re.IGNORECASE)
_PARTIAL = re.compile(r"\bat the box\b|\bpartial\b|到点|时间到", re.IGNORECASE)


def _time_box_text(state: _State) -> tuple[str, int]:
    sections = [section for section in state.brief.all("time_box") if section.text.strip()]
    if sections:
        return "\n".join(section.text for section in sections), sections[0].line
    for index, line in enumerate(state.masked):
        if _TIME_BOX_WORDS.search(line):
            return line, index + 1
    return "", 0


def _bl07_time_box(state: _State) -> None:
    text, line = _time_box_text(state)
    minutes = state.value("time_box_minutes") or state.brief.meta.get("time_box_min")
    if not text and not minutes:
        state.add("BL07", "no time box; give a duration counted from the run's start (time_box_minutes or a Time box section)")
        return
    if not text:
        return
    match = _ABSOLUTE_TIME.search(text)
    if match:
        state.add("BL07", f"the time box uses {match.group(0).strip()!r}, a clock time or date that may have passed before "
                          f"the run starts; give a duration from the run's start", line)
    elif not _RELATIVE_ANCHOR.search(text):
        state.add("BL07", "the time box does not say it counts from the run's start", line, severity="warn")


def _bl08_partial(state: _State) -> None:
    text, line = _time_box_text(state)
    if text and not _PARTIAL.search(text):
        state.add("BL08", "the time box does not say what to deliver when it runs out ('at the box: ... partial: <what is left>')", line)


_OVERRIDE_LINE = re.compile(
    r"^\s*(?:#+\s*)?(?:\*\*|__)?(?:update|addendum|amendment|override)s?(?:\*\*|__)?\s*(?:[:：\-—(]|\d|v\d|$)"
    r"|^\s*(?:#+\s*(?:追加|更新)|(?:追加|更新)\s*[:：])",
    re.IGNORECASE,
)
_OVERRIDE_PHRASE = re.compile(r"\boverrides? (?:part|section|the above)\b|\bsupersedes?\b|\bignore (?:the above|previous|all previous|earlier)\b",
                              re.IGNORECASE)


def _bl09_override(state: _State) -> None:
    for index, line in enumerate(state.masked):
        if not line.strip():
            continue
        match = _OVERRIDE_LINE.match(line) or _OVERRIDE_PHRASE.search(line)
        if match:
            state.add("BL09", f"{match.group(0).strip()!r} changes the brief in place; issue a new version with Done "
                              f"rewritten instead", index + 1)


_SELF_SCORE = re.compile(r"\bself[- ]?scor(?:e|es|ing)\b|\bscore your own\b|\brate your own\b|自评|自我评分", re.IGNORECASE)
_NEGATION_BEFORE = re.compile(r"(?:\bno|\bnot|\bnever|\bdon['’]?t|\bdo not|\bwithout|\bavoid|不要|不|禁止|无需|别)\W{0,3}(?:\w+\W+){0,2}$",
                              re.IGNORECASE)


def _bl10_self_score(state: _State) -> None:
    asks, forbids = [], []
    for index, line in enumerate(state.masked):
        for match in _SELF_SCORE.finditer(line):
            negated = _NEGATION_BEFORE.search(line[max(0, match.start() - 30): match.start()])
            (forbids if negated else asks).append(index + 1)
    if asks and forbids:
        state.add("BL10", f"line {asks[0]} asks for a self-score and line {forbids[0]} says no self-score", asks[0])


_NO_PUSH = re.compile(r"\b(?:don['’]?t|do not|never|not to)\s+push\b|\bdo not push\b|\bnot push\b|不要\s*push|不(?:要)?推送",
                      re.IGNORECASE)


def _bl11_no_push(state: _State) -> None:
    if state.seat == "executor" and not _NO_PUSH.search(state.body()):
        state.add("BL11", "the executor brief does not say the seat leaves pushing and merging to the commander")


_BLOCKER_EXIT = re.compile(r"NEEDS_LEAD|BLOCKED\.md|\bblocker plus one targeted question\b|\bblocked:\s", re.IGNORECASE)


def _bl13_blocker_exit(state: _State) -> None:
    if state.seat in ("executor", "writer") and not _BLOCKER_EXIT.search(state.body()):
        state.add("BL13", "no named blocker exit; tell the seat how to report a blocker (NEEDS_LEAD.md, or 'blocked: <why>')")


_ASK_FIRST = re.compile(
    r"\bask (?:first|the (?:commander|lead|owner))\b|\bneeds? (?:the )?(?:commander|lead|owner)\b"
    r"|\bneeds? (?:owner |commander )?approval\b|\b(?:owner|commander) decides\b|\bget (?:owner |commander )?approval\b"
    r"|\bescalate\b|先问|需要批准|需要确认",
    re.IGNORECASE,
)


def _bl14_your_call(state: _State) -> None:
    text = state.brief.text("your_call")
    if not text.strip():
        state.add("BL14", "no Your call section; list what the seat decides alone, so it can use its own judgment")
        return
    lines = [line.strip(" -*\t") for line in text.split("\n") if line.strip()]
    if not any(not _ASK_FIRST.search(line) and len(line.split()) >= 2 for line in lines):
        state.add("BL14", "Your call lists nothing the seat decides alone")
    if state.seat == "executor" and not _ASK_FIRST.search(text):
        state.add("BL14", "Your call does not say what the executor asks first (scope changes, public interfaces, deletions ...)")


_PLAN_FIRST = re.compile(
    r"\bpreamble\b|\bstatus updates? every\b|\bwait for (?:my |the |owner |commander )?approval before (?:starting|editing|you start|you edit)\b"
    r"|\b(?:share|outline|explain|present|show)\s+(?:me\s+)?(?:a|your|the)\s+plan\s+(?:first|before)\b",
    re.IGNORECASE,
)


def _bl15_plan_first(state: _State) -> None:
    if state.seat != "executor" or state.vendor not in ("codex", "gpt"):
        return
    if re.search(r"\bplan\b", state.brief.text("goal"), re.IGNORECASE):
        return
    match = _PLAN_FIRST.search(state.prose())
    if match:
        state.add("BL15", f"{match.group(0)!r}: asking Codex for a plan, preamble or status updates first can make it stop "
                          f"before the work is done; the written PREFLIGHT.md covers this")


_SAMPLING = re.compile(r"\b(?:temperature|top[_-]p|top[_-]k)\b", re.IGNORECASE)


def _bl18_sampling(state: _State) -> None:
    if state.vendor != "gemini":
        return
    for index, line in enumerate(state.brief.lines):
        if _SAMPLING.search(line):
            state.add("BL18", "Gemini briefs leave sampling parameters at their defaults; creativity comes from the prompt", index + 1)
            return


def _bl19_precedence(state: _State) -> None:
    if state.vendor != "gemini":
        return
    body = state.body()
    if not re.search(r"<(?:persona|role)\b", body):
        return
    precedence = [section.text for section in state.brief.all("precedence")]
    if not precedence:
        state.add("BL19", "a <persona> or <role> without <precedence>; put the hard limits first so the voice cannot override them")
    elif not precedence[0].strip().lower().startswith("hard limits"):
        state.add("BL19", "<precedence> does not start with the hard limits")


_FACT_KINDS = ("copy", "store", "release", "support", "promo")


def _bl21_facts(state: _State) -> None:
    if state.seat != "writer" or state.kind not in _FACT_KINDS:
        return
    if state.value("facts") or re.search(r"<facts_source\b|\bfacts of record\b", state.body(), re.IGNORECASE):
        return
    state.add("BL21", f"a writer {state.kind} brief needs a facts source (a 'Facts of record:' line), so no claim is invented")


_SECRETS = (
    ("an API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("an AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("a GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}")),
    ("a Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{8,}")),
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)


def _bl22_secrets(state: _State) -> None:
    for index, line in enumerate(state.brief.lines):
        for label, regex in _SECRETS:
            if regex.search(line):
                state.add("BL22", f"this line holds what looks like {label}; take it out, because briefs are copied into "
                                  f"prompts and logs as they are", index + 1)
                break


_ACRONYMS = frozenset("""
JSON JSONL YAML TOML HTML HTTP HTTPS UTF8 ASCII VRAM NVML CUDA README LICENSE TODO FIXME NOTE UUID GUID WSL EOD
REST GRPC SQLITE CSV TSV PDF PNG JPEG WEBP AGENTS CLAUDE GEMINI CODEX PREFLIGHT REPORT DONE NEEDS LEAD DECLINED
BLOCKED HOLD SHA256 POSIX MSVC LLVM GLTF USDZ OAUTH
""".split())  # fmt: skip
_CAPS_WORD = re.compile(r"(?<![\w./\\`-])[A-Z]{4,}(?![\w./\\`-])")


def _bl23_shouting(state: _State) -> None:
    prose = state.prose()
    shouted = [word for word in _CAPS_WORD.findall(prose) if word not in _ACRONYMS]
    if len(shouted) > 3:
        state.add("BL23", f"{len(shouted)} shouted words ({', '.join(dict.fromkeys(shouted[:5]))}); current models "
                          f"over-apply emphasis, so state the rule once with its reason")
    if "!!" in prose:
        state.add("BL23", "'!!' in the brief; state the rule once with its reason")


_ABSOLUTE_WORD = re.compile(r"\bnever\b|\balways\b|\bmust not\b|\bunder no circumstances\b|不要|禁止|绝不", re.IGNORECASE)
_REASON = re.compile(
    r"\bbecause\b|\bso that\b|\bsince\b|,\s*so\b|—|\bto (?:avoid|keep|prevent|make sure|ensure)\b|\botherwise\b|\bor else\b"
    r"|因为|以免|否则|为了",
    re.IGNORECASE,
)


def _bl24_bare_absolutes(state: _State) -> None:
    found = 0
    for index, line in enumerate(state.masked):
        match = _LIST_ITEM.match(line)
        if not match:
            continue
        item = match.group(3)
        if _ABSOLUTE_WORD.search(item) and not _REASON.search(item):
            found += 1
            if found <= 10:
                state.add("BL24", f"{_clip(item)!r} is absolute with no reason; models treat it as unbendable, "
                                  f"so say why (or move it to the hard limits)", index + 1)


_ALWAYS_ASK = re.compile(r"\balways ask\b|\bask before (?:any|every)\b|\bask me before\b|\bconfirm every\b"
                         r"|\bcheck with me before anything\b|每一步都(?:要)?确认", re.IGNORECASE)
_THOROUGH = re.compile(r"\bbe thorough\b|\bfull picture\b|\bleave no stone\b|\bread every file\b|\bexhaustive(?:ly)?\b"
                       r"|\bdon['’]?t stop\b|\bdo not stop until\b|\buntil (?:it(?:['’]s| is) )?perfect\b"
                       r"|\bas much as (?:possible|you can)\b|无限优化", re.IGNORECASE)


def _phrase_rule(rule_id: str, regex: re.Pattern[str], advice: str):
    def check(state: _State) -> None:
        for index, line in enumerate(state.masked):
            match = regex.search(line)
            if match:
                state.add(rule_id, f"{match.group(0)!r}: {advice}", index + 1)

    return check


_UNBOUNDED = re.compile(r"\b(?:every|all|entire|whole|everything)\b|全部|所有", re.IGNORECASE)


def _bl27_unbounded(state: _State) -> None:
    goal = state.brief.text("goal")
    match = _UNBOUNDED.search(goal)
    if not match:
        return
    scope = "\n".join([goal, state.brief.text("constraints")])
    if re.search(r"\d", scope) or referenced_paths(scope) or len(_LIST_ITEM.findall(scope)) >= 2:
        return
    mode = str(state.value("mode") or state.value("effort") or "").lower()
    severity = "error" if mode in ("persistent", "continuous") else None
    state.add("BL27", f"the Goal says {match.group(0)!r} with no count or item list; name the items or a cap", 0, severity)


_EVIDENCE = re.compile(r"\d|`[^`]+`|\"[^\"\n]{3,}\"|“[^”\n]{3,}”|‘[^’\n]{3,}’|「[^」\n]{2,}」|#\d+")


def _bl28_why_evidence(state: _State) -> None:
    why = state.brief.text("why")
    if why.strip() and not _EVIDENCE.search(why) and not referenced_paths(why):
        state.add("BL28", "Why has no evidence (a number, a path, a quote, failing output or an issue id); "
                          "evidence lets the seat fix the cause rather than one instance")


_AESTHETIC = re.compile(r"\b(?:polished|beautiful|lived-in|premium|natural|high[- ]quality|stunning|amazing|best)\b|精致|高级",
                        re.IGNORECASE)


def _bl29_aesthetic(state: _State) -> None:
    for section in state.brief.all("acceptance"):
        for item in _items(section.text):
            match = _AESTHETIC.search(item)
            if match and not re.search(r"\breference\s*:|\bdefects?\b|\bfixed\s*:", item, re.IGNORECASE):
                state.add("BL29", f"Done item {_clip(item)!r} sets a taste bar ({match.group(0)!r}) without a reference "
                                  f"or the defects to fix", section.line)


def _bl31_siblings(state: _State) -> None:
    siblings = state.value("siblings")
    if isinstance(siblings, str):
        siblings = [item.strip() for item in siblings.split(",")]
    if not isinstance(siblings, list):
        return
    context = state.brief.text("context")
    for sibling in siblings:
        name = str(sibling).strip()
        if name and name.lower() != "none" and name not in context:
            state.add("BL31", f"sibling {name!r} is not named in Context with the paths it owns")


_EXECUTOR_REPORT = ("changed", "where", "verified by", "not verified", "risks", "open questions")
_COPY_REPORT = ("final text", "change log", "flags")


def _bl32_report(state: _State) -> None:
    report = state.brief.text("report").lower()
    if state.seat == "executor":
        missing = [word for word in _EXECUTOR_REPORT if word not in report]
    elif state.seat == "writer" and state.kind == "copy":
        missing = [word for word in _COPY_REPORT if word not in report]
    else:
        return
    if missing:
        state.add("BL32", f"the Report section does not ask for: {', '.join(missing)}")


def _bl33_scope(state: _State) -> None:
    if state.seat == "executor" and not re.search(r"\bout of scope\b|\bexactly and only\b", state.body(), re.IGNORECASE):
        state.add("BL33", "the executor brief states no scope ('Out of scope: ...' or 'exactly and only')")


def _bl34_gemini_layout(state: _State) -> None:
    if state.vendor != "gemini":
        return
    tags = [m for m in _TAG.finditer(state.body()) if m.group(1).lower() in _TAG_KEYS]
    if not tags:
        return
    headings = [i for i in range(state.brief.body_start, len(state.brief.lines))
                if i not in state.brief.fenced and _HEADING.match(state.brief.lines[i])]
    if headings:
        state.add("BL34", "the brief mixes XML tags and Markdown headings; use one delimiter style", headings[0] + 1)
    last = tags[-1]
    if last.group(1).lower() != "task" or "based on the information above" not in last.group(2).lower():
        state.add("BL34", "the brief does not end with a <task> that starts from 'Based on the information above'")


_VISIBLE_REASONING = re.compile(r"\bthink step by step\b|\bshow your (?:reasoning|work|thinking)\b|\bexplain your reasoning\b",
                                re.IGNORECASE)


def _bl35_reasoning(state: _State) -> None:
    if state.vendor != "gemini":
        return
    match = _VISIBLE_REASONING.search(state.prose())
    if match:
        state.add("BL35", f"{match.group(0)!r}: the model reasons internally; end with a check against a named checklist instead")


def _bl37_date(state: _State) -> None:
    goal = state.brief.text("goal")
    if state.kind != "research" and not re.search(r"\b(?:latest|current|recent|today)\b", goal, re.IGNORECASE):
        return
    if not re.search(r"today['’]s date\s*[:：]", state.body(), re.IGNORECASE):
        state.add("BL37", "date-sensitive work without a 'Today's date:' line; models can be wrong about the current year")


_PAIRS: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    ("brevity and completeness",
     re.compile(r"\bbe (?:concise|brief)\b|\bconcise(?:ly)?\b|\bkeep it (?:short|brief)\b", re.IGNORECASE),
     re.compile(r"\berr on the side of completeness\b|\bexhaustive(?:ly)?\b|\bcover everything\b|\bbe thorough\b", re.IGNORECASE)),
    ("asking",
     re.compile(r"\b(?:don['’]?t|do not|never) ask\b", re.IGNORECASE),
     re.compile(r"\balways ask\b|\bask before (?:any|every)\b|\bconfirm every\b", re.IGNORECASE)),
    ("stopping",
     re.compile(r"\b(?:don['’]?t|do not|never) stop\b|\bkeep going until\b|\buntil (?:it(?:['’]s| is) )?perfect\b", re.IGNORECASE),
     _TIME_BOX_WORDS),
)


def _bl38_pairs(state: _State) -> None:
    prose = state.prose()
    for topic, first, second in _PAIRS:
        a, b = first.search(prose), second.search(prose)
        if a and b:
            line = prose.count("\n", 0, a.start()) + 1
            state.add("BL38", f"conflicting instructions about {topic}: {a.group(0)!r} and {b.group(0)!r}; "
                              f"say which wins, or ask the writer seat to audit them", line)


def _bl39_steps(state: _State) -> None:
    run: list[str] = []
    start = 0
    lines = [raw if masked.strip() else "" for raw, masked in zip(state.brief.lines, state.masked)]
    for index, line in enumerate([*lines, ""]):
        match = _LIST_ITEM.match(line)
        if match and match.group(2):
            if not run:
                start = index + 1
            run.append(match.group(3))
            continue
        if line.strip() and run and line.startswith((" ", "\t")):
            continue
        if len(run) > 5 and sum(_checkable(item) for item in run) * 2 < len(run):
            state.add("BL39", f"{len(run)} numbered steps, most with no checkable end state; give steps only where the "
                              f"exact path matters, each with a check", start)
        run = []


def _bl40_audit(state: _State) -> None:
    if state.kind != "audit":
        return
    body = state.body().lower()
    missing = [phrase for phrase in ("no conflict found", "quote both", "did not open") if phrase not in body]
    if missing:
        state.add("BL40", f"the audit brief does not say: {', '.join(repr(m) for m in missing)}")


def _tf01_paths(state: _State) -> None:
    if state.listing is None:
        return
    brief = state.brief
    skipped_lines: set[int] = set(range(brief.body_start))
    for first, last in brief.ranges("acceptance", "report", "time_box", "hard_limits", "preflight"):
        skipped_lines.update(range(max(first - 1, 0), last))
    body = "\n".join(brief.lines[brief.body_start:])
    outputs = {_clean(path).casefold() for path in guards.write_targets(body, read_contexts=False)}
    templates_dir = _clean(state.settings.templates_dir).casefold() if state.settings.templates_dir else ""
    unchecked: list[str] = []
    reported: set[str] = set()
    for number, path in referenced_paths("\n".join(brief.lines)):
        if number - 1 in skipped_lines:
            continue
        norm = path.casefold()
        base = norm.rsplit("/", 1)[-1]
        if base in KNOWN_OUTPUTS or norm in outputs or norm.startswith("seats/"):
            continue
        if templates_dir and (norm + "/").startswith(templates_dir + "/"):
            continue
        if _ROOTED.match(path) and not path.startswith(("./", "../")):
            relative = _relative_to_root(path, state.root)
            if relative is None:
                unchecked.append(path)
                continue
            norm = relative.casefold()
        else:
            norm = posixpath.normpath(norm)
            if norm.startswith("../"):
                unchecked.append(path)
                continue
        if norm in reported or state.listing.exists(norm):
            continue
        reported.add(norm)
        state.add("TF01", f"{path} is referenced but not in the folder listing; fix the path or add the file", number)
    if unchecked:
        state.add("TF01", f"{len(unchecked)} path(s) outside the folder were not checked: {', '.join(unchecked[:3])}",
                  severity="warn")


def _relative_to_root(path: str, root: Path | None) -> str | None:
    if root is None:
        return None
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return None


_FIELD = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


def _tf02_context_rules(state: _State) -> None:
    task_type = state.value("task_type")
    if not isinstance(task_type, str) or task_type not in state.settings.context_rules:
        return
    cited = [path.casefold() for _, path in referenced_paths("\n".join(state.brief.lines))]
    for rule in state.settings.context_rules[task_type]:
        names = _FIELD.findall(rule)
        missing = [name for name in names if not isinstance(state.value(name), (str, int, float)) or str(state.value(name)) == ""]
        if missing:
            state.add("TF02", f"task type {task_type!r} needs a source matching {rule}, but the brief does not give "
                              f"{', '.join(missing)}")
            continue
        pattern = _FIELD.sub(lambda m: str(state.value(m.group(1))), rule)
        regex = glob_to_regex(pattern.casefold())
        if any(regex.fullmatch(path) or path == pattern.casefold() for path in cited):
            continue
        message = f"task type {task_type!r} needs a source matching {pattern}, and the brief cites none"
        if state.listing is not None:
            found = state.listing.matching(pattern)
            message += f" (found: {', '.join(found[:3])})" if found else "; no file in the folder matches it either"
        state.add("TF02", message)


def _tf03_opposites(state: _State) -> None:
    rules = hygiene.extract_rules("brief", "\n".join(state.masked))
    for finding in hygiene.contradictions(rules):  # shared with the hygiene check
        state.add("TF03", finding.message.replace("brief:", "line "), finding.line)


_VERBATIM = re.compile(r"(?im)^.{0,60}\b(?:verbatim|in (?:their|the owner['’]s) words)\b.{0,10}[:：]\s*\S"
                       r"|^\s*(?:#+\s*)?owner['’]?s? request\b.*(?:[:：]\s*\S|$)")


def _tf04_owner_request(state: _State) -> None:
    if str(state.value("origin") or "").lower() != "owner":
        return
    if not _VERBATIM.search(state.body()):
        state.add("TF04", "the brief comes from an owner request but does not carry it verbatim "
                          "(an 'Owner's request, verbatim:' line), so drift from it cannot be seen at review")


_ROLE_TAG = re.compile(r"\b(?:inspiration|spec|role\s*[:=])\b|灵感|规格", re.IGNORECASE)


def _tf05_reference_roles(state: _State) -> None:
    brief = state.brief
    skipped: set[int] = set()
    for first, last in brief.ranges("acceptance", "report", "time_box"):
        skipped.update(range(max(first - 1, 0), last))
    outputs = {_clean(path).casefold() for path in guards.write_targets(state.body(), read_contexts=False)}
    untagged: list[tuple[int, str]] = []
    for number, path in referenced_paths("\n".join(brief.lines)):
        if number - 1 in skipped or number - 1 < brief.body_start or path.casefold() in outputs:
            continue
        extension = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if extension in _IMAGE_EXTENSIONS and not _ROLE_TAG.search(brief.lines[number - 1]):
            untagged.append((number, path))
    if untagged:
        shown = ", ".join(path for _, path in untagged[:3])
        state.add("TF05", f"reference image(s) without a role ({shown}); tag each as inspiration or as spec to copy",
                  untagged[0][0])


_UNSOURCED_GUARD = "unsourced-conditional-rules"


def _tf06_unsourced(state: _State) -> None:
    guard = next(item for item in guards.BUILTIN_GUARDS if item.name == _UNSOURCED_GUARD)
    found = guard.detect(guards.GuardContext(now=guards.EXAMPLE_NOW, brief=state.prose()))
    if found:
        state.add("TF06", f"{found}; cite the owner decision or recorded procedure each comes from, or drop it")


_LEFTOVER = re.compile(r"(?<!\{)\{[a-z_][a-z0-9_]*\??\}(?!\})")


def _tf07_placeholders(state: _State) -> None:
    for index, line in enumerate(state.masked):
        match = _LEFTOVER.search(line)
        if match:
            state.add("TF07", f"unfilled placeholder {match.group(0)}", index + 1)


_BRIEF_WRITES = "the brief writes"
_CARD_NEEDS = "a done_when check needs"


def _write_list(state: _State) -> tuple[str, ...] | None:
    """The task's write list: ``allowed_writes`` in the front matter, else the one given to
    ``lint`` (``ALLOWED_WRITES.txt``). ``None``: the task has none, so nothing is compared."""
    stated = state.brief.meta.get("allowed_writes")
    if isinstance(stated, list) and any(isinstance(item, str) and item.strip() for item in stated):
        return tuple(item.strip() for item in stated if isinstance(item, str) and item.strip())
    return state.allowed_writes or None


def _named_writes(state: _State) -> list[tuple[str, int, str]]:
    """``(path, line, where)`` for every file the brief asks to write (the rule of the
    ``brief-scope-vs-allowed-writes`` guard: Files / Output / Proof / Done-when lines and
    sections, and paths after a write verb) and every file its ``done_when`` checks need."""
    brief = state.brief
    found: dict[str, tuple[str, int, str]] = {}
    for path in guards.write_targets(state.body()):
        line = next((index + 1 for index in range(brief.body_start, len(brief.lines))
                     if path in brief.lines[index].replace("\\", "/")), 0)
        found.setdefault(path.casefold(), (path, line, _BRIEF_WRITES))
    for path in done_paths(brief.meta.get("done_when")):
        found.setdefault(_clean(path).casefold(), (_clean(path), 0, _CARD_NEEDS))
    return list(found.values())


def _tf08_write_list(state: _State) -> None:
    allowed = _write_list(state)
    if allowed is None:
        return
    root = str(state.root) if state.root is not None else ""
    shown = ", ".join(allowed[:5]) + (f" and {len(allowed) - 5} more" if len(allowed) > 5 else "")
    folder = state.task_folder
    for path, line, where in _named_writes(state):
        if guards.write_list_covers(path, allowed, folder, root):
            continue
        base = ""
        if where == _BRIEF_WRITES and guards.inside_write_list(path, allowed, folder, root):
            # A path in the brief's text may be meant from the task folder (the guard's rule).
            # It is read from the project root when its first folder exists there and not in the task folder.
            top = _clean(path).split("/")[0].casefold()
            listing = state.listing
            if "/" not in _clean(path) or listing is None or not listing.exists(top) \
                    or (folder and listing.exists(f"{folder}/{top}")):
                continue
            base = f" ({top}/ is a folder of the project, so the path is read from the project root)"
        state.add("TF08", f"{where} {path}, which no write-list entry covers ({shown}){base}; add it to the write list "
                          f"or change the brief, or the job cannot finish that part", line)


def _tf09_wide_write_list(state: _State) -> None:
    allowed = _write_list(state)
    factor = state.settings.lint_allowlist_width
    if allowed is None or state.listing is None or factor <= 0:
        return
    # single files outside the job's own folder (a bare name is a file in that folder)
    named = [path for path, _, _ in _named_writes(state) if "/" in path and not any(char in path for char in "*?[")]
    if not named:
        return  # the brief lists no such file, so there is nothing to compare the list with
    root = str(state.root) if state.root is not None else ""
    own = state.task_folder  # the job's own folder is not counted
    covered = [name for name in state.listing.files
               if guards.write_list_covers(name, allowed, "", root) and not (own and guards.write_list_covers(name, (), own, root))]
    if len(covered) > factor * len(named):
        state.add("TF09", f"the write list ({', '.join(allowed[:5])}) covers {len(covered)} files in the folder, the brief "
                          f"names {len(named)} (more than {factor:g} times as many); narrow the write list to what the "
                          f"job needs, or name the folders in the brief", severity="warn")


_CHECKS = (
    _bl01_front_matter,
    _bl02_sections,
    _bl03_hard_limits,
    _bl05_checkable_done,
    _bl06_score_target,
    _bl07_time_box,
    _bl08_partial,
    _bl09_override,
    _bl10_self_score,
    _bl11_no_push,
    _bl13_blocker_exit,
    _bl14_your_call,
    _bl15_plan_first,
    _bl18_sampling,
    _bl19_precedence,
    _bl21_facts,
    _bl22_secrets,
    _bl23_shouting,
    _bl24_bare_absolutes,
    _phrase_rule("BL25", _ALWAYS_ASK, "blanket ask rules hold back routine work; list what needs approval instead"),
    _phrase_rule("BL26", _THOROUGH, "maximal-thoroughness wording causes over-gathering and early stops; bound the scope instead"),
    _bl27_unbounded,
    _bl28_why_evidence,
    _bl29_aesthetic,
    _bl31_siblings,
    _bl32_report,
    _bl33_scope,
    _bl34_gemini_layout,
    _bl35_reasoning,
    _bl37_date,
    _bl38_pairs,
    _bl39_steps,
    _bl40_audit,
    _tf01_paths,
    _tf02_context_rules,
    _tf03_opposites,
    _tf04_owner_request,
    _tf05_reference_roles,
    _tf06_unsourced,
    _tf07_placeholders,
    _tf08_write_list,
    _tf09_wide_write_list,
)
