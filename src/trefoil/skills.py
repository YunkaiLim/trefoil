"""Point agents at the right skill files without pasting them into the brief.

A skill is a folder holding a ``SKILL.md`` whose YAML front matter has a ``name``
and a ``description``. Only that front matter is read; skill bodies are never
loaded or copied, because every pasted line costs context tokens in every run.

* ``resolve(names, roots)`` finds named skills, first root first.
* ``suggest(brief, roots, top)`` ranks skills by keyword overlap with a brief.
* ``prompt_section(resolved)`` renders the "Read these skill files first:" list.

Roots come from ``[skills] paths`` in ``trefoil.toml``; relative roots are taken from
the project root and ``~`` is expanded.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from trefoil.config import load_extension_table

SKILL_FILE = "SKILL.md"
DEFAULT_ROOTS = (".claude/skills", ".agents/skills", "skills", "~/.claude/skills")
SECTION_TITLE = "Read these skill files first:"
MAX_FRONT_MATTER_BYTES = 64 * 1024
MAX_DESCRIPTION_CHARS = 300
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_WORD = re.compile(r"[a-z0-9][a-z0-9+#]*")
_STOPWORDS = frozenset(
    "the and for with that this from into onto your you are was were will would should could have has had not but "
    "use used using when what which who how why all any can its it's our out about over under then than them they "
    "their there these those also each every more most some such only very just like make made task tasks work file "
    "files skill skills read write new one two get set".split()
)


class SkillsError(ValueError):
    """Raised with every problem found: unknown skills, bad names, a bad ``[skills]`` table."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


class SkillRef(NamedTuple):
    name: str
    path: Path  # the SKILL.md file
    description: str


class SkillMatch(NamedTuple):
    name: str
    path: Path
    description: str
    score: float
    matched: tuple[str, ...]  # brief words found in the skill's name or description


def roots_from_config(root: Path, table: Mapping[str, Any] | None = None) -> tuple[Path, ...]:
    """Skill roots from a ``[skills]`` table (read from ``<root>/trefoil.toml`` when not
    given). ``paths`` defaults to ``DEFAULT_ROOTS``. Raises ``SkillsError``."""
    if table is None:
        table = load_extension_table(root, "skills")
    problems: list[str] = []
    if not isinstance(table, Mapping):
        raise SkillsError(["[skills] must be a table"])
    for key in table:
        if key != "paths":
            problems.append(f"[skills] unknown key {key!r}")
    paths = table.get("paths", list(DEFAULT_ROOTS))
    if not isinstance(paths, list) or not all(isinstance(item, str) and item.strip() for item in paths):
        problems.append("[skills] paths must be a list of folders")
        paths = []
    if problems:
        raise SkillsError(problems)
    result = []
    for item in paths:
        path = Path(item.strip()).expanduser()
        result.append(path if path.is_absolute() else Path(root) / path)
    return tuple(dict.fromkeys(result))


def read_front_matter(path: Path) -> dict[str, Any]:
    """The YAML front matter of ``path`` as a dict ({} when there is none).

    Reads line by line and stops at the closing ``---``, so the body is never loaded."""
    lines: list[str] = []
    size = 0
    with Path(path).open("r", encoding="utf-8-sig", errors="replace") as handle:
        first = handle.readline()
        if first.strip() != "---":
            return {}
        for line in handle:
            size += len(line)
            if line.strip() == "---":
                break
            if size > MAX_FRONT_MATTER_BYTES:
                return {}
            lines.append(line)
        else:
            return {}
    text = "".join(lines)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        data = _loose_front_matter(text)
    return data if isinstance(data, dict) else {}


def discover(roots: Iterable[Path]) -> list[SkillRef]:
    """Every ``<root>/<folder>/SKILL.md``. When two roots hold the same name the first wins."""
    found: dict[str, SkillRef] = {}
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for folder in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            skill_file = folder / SKILL_FILE
            if not folder.is_dir() or not skill_file.is_file():
                continue
            ref = _ref(folder.name, skill_file)
            found.setdefault(ref.name.lower(), ref)
    return sorted(found.values(), key=lambda ref: ref.name.lower())


def resolve(names: Iterable[str], roots: Iterable[Path]) -> list[SkillRef]:
    """Find each named skill as ``<root>/<name>/SKILL.md``, searching roots in order.

    Raises ``SkillsError`` listing every bad or unknown name."""
    roots = [Path(root) for root in roots]
    problems: list[str] = []
    result: list[SkillRef] = []
    for name in dict.fromkeys(names):
        if not isinstance(name, str) or not _NAME.fullmatch(name.strip()) or name.strip() in (".", ".."):
            problems.append(f"skill name {name!r} must be a folder name of letters, digits, '.', '_' or '-'")
            continue
        name = name.strip()
        for root in roots:
            skill_file = root / name / SKILL_FILE
            if skill_file.is_file():
                result.append(_ref(name, skill_file))
                break
        else:
            searched = ", ".join(root.as_posix() for root in roots) or "no roots"
            problems.append(f"unknown skill {name!r} (looked for {name}/{SKILL_FILE} in {searched})")
    if problems:
        raise SkillsError(problems)
    return result


def suggest(brief: str, roots: Iterable[Path], top: int = 5) -> list[SkillMatch]:
    """Skills ranked by keyword overlap between ``brief`` and each skill's name and
    description. A word in the name counts twice. Skills with no overlap are left out."""
    if type(top) is not int or top < 1:
        raise ValueError("top must be a whole number of 1 or more")
    wanted = set(_words(brief))
    if not wanted:
        return []
    matches: list[SkillMatch] = []
    for ref in discover(roots):
        name_words = set(_words(ref.name.replace("-", " ").replace("_", " ")))
        description_words = set(_words(ref.description))
        matched = sorted(wanted & (name_words | description_words))
        if not matched:
            continue
        score = sum(2.0 if word in name_words else 1.0 for word in matched)
        matches.append(SkillMatch(ref.name, ref.path, ref.description, score, tuple(matched)))
    matches.sort(key=lambda match: (-match.score, match.name.lower()))
    return matches[:top]


def prompt_section(resolved: Sequence[SkillRef | SkillMatch], base: Path | None = None) -> str:
    """``Read these skill files first:`` and one line per skill: its path and its one-line
    description. Paths are shown relative to ``base`` when they sit under it. Returns ""
    for an empty list."""
    if not resolved:
        return ""
    lines = [SECTION_TITLE]
    for ref in resolved:
        shown = _shown_path(Path(ref.path), base)
        lines.append(f"- {shown}" + (f": {ref.description}" if ref.description else ""))
    return "\n".join(lines) + "\n"


def _ref(folder_name: str, skill_file: Path) -> SkillRef:
    try:
        meta = read_front_matter(skill_file)
    except OSError:
        meta = {}
    name = meta.get("name")
    name = name.strip() if isinstance(name, str) and name.strip() else folder_name
    return SkillRef(name, skill_file, _one_line(meta.get("description")))


def _one_line(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if len(text) > MAX_DESCRIPTION_CHARS:
        text = text[: MAX_DESCRIPTION_CHARS - 3].rstrip() + "..."
    return text


def _loose_front_matter(text: str) -> dict[str, str]:
    """``key: value`` lines, for front matter that is not strict YAML (unquoted colons)."""
    data: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if match:
            data[match.group(1)] = match.group(2).strip().strip("\"'")
    return data


def _words(text: str) -> list[str]:
    words = []
    for word in _WORD.findall((text or "").lower()):
        if len(word) < 3 or word in _STOPWORDS:
            continue
        words.append(_stem(word))
    return words


def _stem(word: str) -> str:
    """A crude plural fold so that 'meshes' meets 'mesh' and 'textures' meets 'texture'."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "xes", "sses")):
        return word[:-2]
    if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _shown_path(path: Path, base: Path | None) -> str:
    if base is not None:
        try:
            return path.resolve().relative_to(Path(base).resolve()).as_posix()
        except ValueError:
            pass
    return path.as_posix()
