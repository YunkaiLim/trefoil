"""Hygiene check: lint instruction files, skills and workflows.

Finds duplicates, contradictions, references to files or commands that no longer
exist, oversized files, and rules without a stated reason. It proposes the
mechanical fixes as a diff and writes nothing unless the user applies it.

The checks are word-level heuristics, not language understanding: they report
candidates for a person to look at.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trefoil.gate import glob_to_regex
from trefoil.gitutil import project_files

DEFAULT_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".claude/skills/**/*.md",
    ".claude/commands/**/*.md",
    ".agents/skills/**/*.md",
    ".agent/workflows/**/*.md",
    "skills/**/*.md",
    "workflows/**/*.md",
)
DEFAULT_MAX_LINES = 200
DEFAULT_MAX_BYTES = 16000
KINDS = ("unenforced-rule", "duplicate", "contradiction", "dead-reference", "oversized", "no-reason")
_IGNORE = (".git", ".trefoil", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache")
_MIN_DUPLICATE_WORDS = 4
_MIN_SUBJECT_WORDS = 2

_LIST_ITEM = re.compile(r"^(\s*)(?:([-*+])|(\d+)[.)])\s+(.*)$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_IMPORT = re.compile(r"^@(\S+)\s*$")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_NEGATIVE = re.compile(r"\b(?:never|do not|don't|dont|must not|mustn't|should not|shouldn't|may not|cannot|can't|avoid)\b")
_STRONG = re.compile(
    r"\b(?:always|never|must|do not|don't|dont|should|shall|avoid|only|required|forbidden|mustn't|shouldn't|cannot|can't)\b"
)
_REASON = re.compile(
    r"\b(?:because|since|so that|so|otherwise|in order to|to avoid|to prevent|to keep|to make sure|to ensure|"
    r"reason|why|or else|which|that way|this (?:keeps|lets|means|avoids|prevents|makes))\b"
)
_POLARITY_WORDS = {
    "always", "never", "must", "should", "shall", "do", "not", "don't", "dont", "mustn't", "shouldn't",
    "cannot", "can't", "avoid", "please", "you", "ever", "may",
}  # fmt: skip
_FILE_EXTENSIONS = {
    ".md", ".py", ".toml", ".json", ".yaml", ".yml", ".sh", ".ps1", ".bat", ".cmd", ".txt", ".js", ".ts",
    ".tsx", ".jsx", ".cfg", ".ini", ".lock", ".html", ".css", ".sql", ".rs", ".go",
}  # fmt: skip
_PLACEHOLDER = re.compile(r"[<>{}*$|=\[\]]|\.\.\.|…")
_PATH_WORD = re.compile(r"^[\w.@/\\-]+$")
_INTERPRETERS = {"python", "python3", "py", "node", "bash", "sh", "pwsh", "powershell"}
_SCRIPT_RUNNERS = {"npm", "pnpm", "yarn", "bun"}


class HygieneError(ValueError):
    pass


@dataclass(frozen=True)
class HygieneSettings:
    files: tuple[str, ...] = DEFAULT_FILES
    max_lines: int = DEFAULT_MAX_LINES
    max_bytes: int = DEFAULT_MAX_BYTES
    check_guards: bool = False

    @classmethod
    def from_table(cls, table: Mapping[str, Any]) -> "HygieneSettings":
        problems = [f"[hygiene] unknown key {key!r}" for key in table if key not in {"files", "max_lines", "max_bytes", "check_guards"}]
        files = table.get("files", list(DEFAULT_FILES))
        if not isinstance(files, list) or not all(isinstance(item, str) and item for item in files):
            problems.append("[hygiene] files must be a list of paths or globs")
        guards = table.get("check_guards", False)
        if not isinstance(guards, bool):
            problems.append("[hygiene] check_guards must be true or false")
        numbers = {}
        for key, default in (("max_lines", DEFAULT_MAX_LINES), ("max_bytes", DEFAULT_MAX_BYTES)):
            value = table.get(key, default)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                problems.append(f"[hygiene] {key} must be a whole number of 1 or more")
            numbers[key] = value
        if problems:
            raise HygieneError("; ".join(problems))
        return cls(files=tuple(files), check_guards=guards, **numbers)


@dataclass(frozen=True)
class Rule:
    """One list item or paragraph of an instruction file."""

    file: str
    line: int  # 1-based first line
    end_line: int  # 1-based last line
    text: str
    ordered: bool = False
    has_children: bool = False
    section_reason: bool = False

    @property
    def where(self) -> str:
        return f"{self.file}:{self.line}"


@dataclass(frozen=True)
class Finding:
    kind: str
    file: str
    line: int
    message: str
    related: str = ""
    fixable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "file": self.file,
            "line": self.line,
            "message": self.message,
            "related": self.related,
            "fixable": self.fixable,
        }


@dataclass(frozen=True)
class Report:
    files: tuple[str, ...]
    findings: tuple[Finding, ...]
    fixes: Mapping[str, str] = field(default_factory=dict)  # file -> proposed content
    diff: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"files": list(self.files), "findings": [finding.to_dict() for finding in self.findings], "diff": self.diff}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


# -- entry points --------------------------------------------------------------------


def check(root: Path, settings: HygieneSettings | None = None) -> Report:
    root = Path(root)
    settings = settings or HygieneSettings()
    known = project_files(root, _IGNORE)
    patterns = [glob_to_regex(glob) for glob in settings.files]
    files = [name for name in known if any(pattern.fullmatch(name) for pattern in patterns)]
    texts = {name: _read(root / name) for name in files}
    project = _ProjectFacts(root, known)

    findings: list[Finding] = []
    rules: list[Rule] = []
    for name in files:
        text = texts[name]
        findings.extend(_oversized(name, text, settings))
        findings.extend(_dead_references(name, text, project, settings.check_guards))
        rules.extend(extract_rules(name, text))
    duplicates = _duplicates(rules)
    findings.extend(duplicates)
    findings.extend(contradictions(rules))
    findings.extend(_no_reason(rules))
    findings.sort(key=lambda finding: (files.index(finding.file), finding.line, KINDS.index(finding.kind)))

    fixes = _fixes(texts, rules, duplicates)
    diff = "".join(
        "".join(
            difflib.unified_diff(
                texts[name].splitlines(keepends=True),
                fixed.splitlines(keepends=True),
                fromfile=f"a/{name}",
                tofile=f"b/{name}",
            )
        )
        for name, fixed in fixes.items()
    )
    return Report(files=tuple(files), findings=tuple(findings), fixes=fixes, diff=diff)


def apply(root: Path, report: Report) -> list[str]:
    """Write the proposed fixes. Call only after the user has agreed to the diff."""
    written = []
    for name, content in report.fixes.items():
        with (Path(root) / name).open("w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        written.append(name)
    return written


def render(report: Report) -> str:
    if not report.files:
        return "No instruction files were found to check."
    lines = [f"Checked {len(report.files)} file(s): " + ", ".join(report.files)]
    if not report.findings:
        lines.append("No findings.")
        return "\n".join(lines)
    counts: dict[str, int] = {}
    for finding in report.findings:
        counts[finding.kind] = counts.get(finding.kind, 0) + 1
    lines.append("Findings: " + ", ".join(f"{counts[kind]} {kind}" for kind in KINDS if kind in counts))
    lines.append("")
    for finding in report.findings:
        fix = "  [fix proposed]" if finding.fixable else ""
        lines.append(f"{finding.file}:{finding.line}: {finding.kind}: {finding.message}{fix}")
    if report.diff:
        lines += ["", "Proposed changes (nothing has been written; run `trefoil hygiene apply` to accept):", "", report.diff.rstrip("\n")]
    return "\n".join(lines)


# -- rule extraction -------------------------------------------------------------------


def extract_rules(file: str, text: str) -> list[Rule]:
    """List items and paragraphs, skipping front matter, headings, code blocks, tables and imports."""
    lines = text.splitlines()
    rules: list[Rule] = []
    index = _front_matter_end(lines)
    section = index
    reason_sections = set()
    sections = {}
    fenced = False
    for i, line in enumerate(lines[index:], index):
        if _FENCE.match(line):
            fenced = not fenced
        if fenced:
            continue
        if line.lstrip().startswith("#"):
            section = i
        sections[i] = section
        if re.search(r"\bwhy\b\s*[:*]|原因[：:]|因为", line, re.I) or (
            (not _LIST_ITEM.match(line) or lines[section].lstrip().startswith("#"))
            and re.search(r"\bbecause\b", line, re.I)
        ):
            reason_sections.add(section)
    fenced = False
    while index < len(lines):
        line = lines[index]
        if _FENCE.match(line):
            fenced = not fenced
            index += 1
            continue
        stripped = line.strip()
        if fenced or not stripped or stripped.startswith(("#", "|", "<!--", ">")) or _IMPORT.match(stripped):
            index += 1
            continue
        item = _LIST_ITEM.match(line)
        indent = len(item.group(1)) if item else None
        parts = [item.group(4) if item else stripped]
        last = index
        cursor = index + 1
        while cursor < len(lines):
            following = lines[cursor]
            if not following.strip() or _FENCE.match(following) or _LIST_ITEM.match(following):
                break
            if following.strip().startswith(("#", "|")):
                break
            if item and len(following) - len(following.lstrip()) <= indent:
                break
            parts.append(following.strip())
            last = cursor
            cursor += 1
        children = False
        if item:
            look = cursor
            while look < len(lines) and not lines[look].strip():
                look += 1
            child = _LIST_ITEM.match(lines[look]) if look < len(lines) else None
            children = bool(child and len(child.group(1)) > indent)
        rules.append(
            Rule(
                file=file,
                line=index + 1,
                end_line=last + 1,
                text=" ".join(parts),
                ordered=bool(item and item.group(3)),
                has_children=children,
                section_reason=sections.get(index) in reason_sections,
            )
        )
        index = cursor
    return rules


def _front_matter_end(lines: Sequence[str]) -> int:
    if lines and lines[0].strip() == "---":
        for index in range(1, len(lines)):
            if lines[index].strip() == "---":
                return index + 1
    return 0


def normalize(text: str) -> str:
    """Lower case, no Markdown marks or punctuation, single spaces."""
    text = re.sub(r"[`*_~]", "", text.lower()).replace("’", "'")
    text = re.sub(r"[^\w\s'/.-]", " ", text)
    words = [word.strip(".-'") for word in text.split()]
    return " ".join(word for word in words if word)


def _first_sentence(text: str) -> str:
    return _SENTENCE_END.split(text.strip(), maxsplit=1)[0]


# -- findings ---------------------------------------------------------------------------


def _oversized(file: str, text: str, settings: HygieneSettings) -> list[Finding]:
    line_count = len(text.splitlines())
    size = len(text.encode("utf-8"))
    over = []
    if line_count > settings.max_lines:
        over.append(f"{line_count} lines (limit {settings.max_lines})")
    if size > settings.max_bytes:
        over.append(f"{size} bytes (limit {settings.max_bytes})")
    if not over:
        return []
    return [Finding("oversized", file, 1, "file is " + " and ".join(over) + "; every line costs context in every session")]


def _duplicates(rules: Sequence[Rule]) -> list[Finding]:
    first: dict[str, Rule] = {}
    findings = []
    for rule in rules:
        if re.fullmatch(r"(?:\*\*.+\*\*|__.+__|[^.?!]+[:：])", rule.text.strip()):
            continue
        key = normalize(rule.text)
        if len(key.split()) < _MIN_DUPLICATE_WORDS:
            continue
        original = first.setdefault(key, rule)
        if original is rule:
            continue
        same_file = original.file == rule.file
        fixable = same_file and not rule.ordered and not rule.has_children
        if fixable:
            note = ""
        elif not same_file:
            note = "; no fix proposed, because each file may be read without the other"
        elif rule.ordered:
            note = "; no fix proposed, because removing a numbered item renumbers the ones after it"
        else:
            note = "; no fix proposed, because it has nested items"
        findings.append(
            Finding("duplicate", rule.file, rule.line, f"says the same as {original.where}{note}", original.where, fixable)
        )
    return findings


def _polarity_and_subject(rule: Rule) -> tuple[str, str]:
    sentence = normalize(_first_sentence(rule.text))
    chinese = re.match(r"^(永远不要|永远不|不要|禁止|不得|永远|必须|始终)\s*(.+)", sentence)
    if chinese:
        negative = chinese[1] in {"永远不要", "永远不", "不要", "禁止", "不得"}
        return "-" if negative else "+", chinese[2].split("因为")[0].strip()
    polarity = "-" if _NEGATIVE.search(sentence) or re.search(r"\b(?:not|won't|won’t|no longer)\b", sentence) else "+"
    sentence = re.sub(r"\b(?:no longer|won't|will)\b", "", sentence)
    words = [word for word in sentence.split() if word not in _POLARITY_WORDS]
    return polarity, " ".join(words)


def contradictions(rules: Sequence[Rule]) -> list[Finding]:
    """Pairs of rules with the same subject and opposite polarity (always / never). Brief
    lint rule TF03 uses the same check."""
    seen: dict[str, tuple[str, Rule]] = {}
    findings = []
    for rule in rules:
        polarity, subject = _polarity_and_subject(rule)
        if len(subject.split()) < _MIN_SUBJECT_WORDS and not re.search(r"[\u3400-\u9fff]{2}", subject):
            continue
        if subject not in seen:
            seen[subject] = (polarity, rule)
            continue
        other_polarity, other = seen[subject]
        if other_polarity != polarity:
            findings.append(
                Finding(
                    "contradiction",
                    rule.file,
                    rule.line,
                    f"says the opposite of {other.where} about: {subject}",
                    other.where,
                )
            )
    return findings


def _no_reason(rules: Sequence[Rule]) -> list[Finding]:
    findings = []
    for rule in rules:
        lowered = rule.text.lower().replace("’", "'")
        strong = _STRONG.search(_first_sentence(lowered)) or re.match("永远|不要|必须|禁止|不得", lowered)
        if strong and not rule.section_reason and not _REASON.search(lowered):
            findings.append(Finding("no-reason", rule.file, rule.line, "rule gives no reason: " + _clip(rule.text, 70)))
    return findings


class _ProjectFacts:
    """What exists in the project, for checking references. Reads files, runs nothing."""

    def __init__(self, root: Path, files: Sequence[str]):
        self.root = root
        self.files = set(files)
        self.basenames = {name.rsplit("/", 1)[-1] for name in files}
        self._scripts: set[str] | None = None
        self._targets: set[str] | None = None

    def local_reference(self, reference: str, file: str) -> bool:
        path = reference.replace("\\", "/")
        if path.startswith(("/", "~", "$")) or ":" in path or ".." in path.split("/"):
            return False
        if path.startswith("./") or "/" not in path:
            return True
        parent = path.split("/", 1)[0]
        return (self.root / parent).is_dir() or (self.root / file).parent.joinpath(parent).is_dir()

    def path_exists(self, reference: str, from_file: str) -> bool:
        if not self.local_reference(reference, from_file):
            return True  # not enough evidence that this path belongs to the project
        reference = reference.replace("\\", "/")
        while reference.startswith("./"):
            reference = reference[2:]
        reference = re.sub(r":\d+(?::\d+)?$", "", reference).rstrip("/")
        if not reference:
            return True
        folder = from_file.rsplit("/", 1)[0] if "/" in from_file else ""
        candidates = [reference] + ([f"{folder}/{reference}"] if folder else [])
        if any((self.root / candidate).exists() for candidate in candidates):
            return True
        return "/" not in reference and reference in self.basenames

    def package_scripts(self) -> set[str]:
        if self._scripts is None:
            try:
                data = json.loads((self.root / "package.json").read_text(encoding="utf-8"))
                scripts = data.get("scripts", {}) if isinstance(data, dict) else {}
                self._scripts = set(scripts) if isinstance(scripts, dict) else set()
            except (OSError, ValueError):
                self._scripts = set()
        return self._scripts

    def make_targets(self) -> set[str]:
        if self._targets is None:
            self._targets = set()
            for name in ("Makefile", "makefile", "GNUmakefile"):
                try:
                    text = (self.root / name).read_text(encoding="utf-8")
                except OSError:
                    continue
                self._targets.update(re.findall(r"^([A-Za-z0-9_.-]+)\s*:(?!=)", text, flags=re.MULTILINE))
        return self._targets


def _dead_references(file: str, text: str, project: _ProjectFacts, guards: bool = False) -> list[Finding]:
    findings = []
    fenced = False
    lines = text.splitlines()
    for number, line in enumerate(lines[_front_matter_end(lines) :], start=_front_matter_end(lines) + 1):
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if fenced:
            continue
        if re.search(r"\b(?:runtime|run time|other repo|another repo|generated at)\b|运行时|其他仓库", line, re.I):
            continue
        imported = _IMPORT.match(line.strip())
        if imported and not project.path_exists(imported.group(1), file):
            findings.append(Finding("dead-reference", file, number, f"imports `{imported.group(1)}`, which does not exist"))
        for span in _CODE_SPAN.findall(line):
            problem = _reference_problem(span.strip(), file, project)
            if problem:
                guard = guards and re.search(r"\b(?:guard|hook)\b|守卫|钩子", line, re.I)
                findings.append(Finding("unenforced-rule" if guard else "dead-reference", file, number, problem))
    return findings


def _reference_problem(span: str, file: str, project: _ProjectFacts) -> str:
    """Why a back-ticked reference is dead, or '' when it resolves or cannot be judged.

    Only things the project itself defines are judged: its files, its package
    scripts and its make targets. Programs on PATH differ per machine, so a
    program missing here says nothing about the instruction.
    """
    if not span or _PLACEHOLDER.search(span) or "://" in span or span.startswith(("-", "~", "/", "@")) or re.match(r"^[A-Za-z]:[\\/]", span):
        return ""
    words = span.split()
    if len(words) == 1:
        if _looks_like_path(span) and not project.path_exists(span, file):
            return f"`{span}` does not exist"
        return ""
    if words[:2] == ["uv", "run"]:
        words = words[2:]
    if len(words) >= 3 and words[0] in _SCRIPT_RUNNERS and words[1] == "run":
        if words[2] not in project.package_scripts():
            return f"`{span}`: package.json has no script named `{words[2]}`"
        return ""
    if len(words) >= 2 and words[0] == "make" and not words[1].startswith("-"):
        if words[1] not in project.make_targets():
            return f"`{span}`: no make target named `{words[1]}`"
        return ""
    target = ""
    if words and words[0] in _INTERPRETERS and len(words) >= 2 and _looks_like_path(words[1]):
        target = words[1]
    elif words and ("/" in words[0] or "\\" in words[0]) and _looks_like_path(words[0]):
        target = words[0]
    if target and not project.path_exists(target, file):
        return f"`{span}`: `{target}` does not exist"
    return ""


def _looks_like_path(word: str) -> bool:
    if not _PATH_WORD.match(word) or word.startswith("-") or word in {".", "..", "/"}:
        return False
    if "/" in word or "\\" in word:
        return True
    dot = word.rfind(".")
    return dot > 0 and word[dot:].lower() in _FILE_EXTENSIONS


# -- fixes --------------------------------------------------------------------------------


def _fixes(texts: Mapping[str, str], rules: Sequence[Rule], duplicates: Sequence[Finding]) -> dict[str, str]:
    by_place = {(rule.file, rule.line): rule for rule in rules}
    drop: dict[str, set[int]] = {}
    for finding in duplicates:
        if finding.fixable:
            rule = by_place[(finding.file, finding.line)]
            drop.setdefault(finding.file, set()).update(range(rule.line, rule.end_line + 1))
    fixes = {}
    for name, numbers in drop.items():
        kept: list[str] = []
        for number, line in enumerate(texts[name].splitlines(keepends=True), start=1):
            if number in numbers:
                continue
            if not line.strip() and kept and not kept[-1].strip():
                continue  # removing an item must not leave two blank lines in a row
            kept.append(line)
        fixes[name] = "".join(kept)
    return fixes


def _read(path: Path) -> str:
    with path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
        return handle.read()


def _clip(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 3] + "..."
