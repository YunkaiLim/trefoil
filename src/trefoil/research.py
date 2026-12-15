"""Research before a run: one lane looks for reusable work and missed points first (D51).

With ``[governor.research]`` set, every new task in a governed group waits until a research
task has run for its brief. The governor adds that task itself, stashed, in a group of the
research lane, with the owner's command template (``command``); the research lane reads the
log folders the owner listed (``log_dirs``, read only) for work that can be reused and for
points the brief's analysis missed, and writes ``RESEARCH.md`` in the task folder. The
governor then puts that report into the brief, inside a marked block, right after the
owner's words and the analysts' sections, and releases the task at a later tick, when every
admission check has run on the brief as it now stands.

Nothing here reads a log itself: the folders are passed to the research lane's own command.
Nothing running is touched: the research task is a new queue entry, and the task it serves
waits stashed, as any held task does.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "BLOCK_BEGIN", "BLOCK_END", "FAILURE_MODES", "MODES", "REPORT_FILE", "REQUEST_FILE", "STATE_FILE", "ResearchSettings",
    "attach", "brief_fingerprint", "fill_command", "is_research_label", "request_text", "research_from_table",
    "research_label", "without_block",
]  # fmt: skip

REPORT_FILE = "RESEARCH.md"
REQUEST_FILE = "RESEARCH_REQUEST.md"
STATE_FILE = "governor_research.json"
MODES = ("hold", "note")
FAILURE_MODES = ("hold", "release")
LABEL_SUFFIX = "-rs"
BLOCK_BEGIN = "<!-- trefoil:research begin -->"
BLOCK_END = "<!-- trefoil:research end -->"
PLACEHOLDERS = ("task_dir", "brief", "request", "report", "log_dirs")
DEFAULT_MAX_CHARS = 8000
DEFAULT_ATTEMPTS = 2

_RESEARCH_LABEL = re.compile(r"-rs(?:-rr\d*)?$")
_BLOCK = re.compile(re.escape(BLOCK_BEGIN) + r".*?" + re.escape(BLOCK_END) + r"\n*", re.DOTALL)
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
_LABEL = re.compile(r"(?im)^[ \t>*_]*owner['’]s request, verbatim[ \t*_]*[:：]")
_HEADING = re.compile(r"^\s{0,3}#{1,6}[ \t]")
_ANALYSIS = re.compile(r"^\s{0,3}#{2,3}[ \t]+analysis[ \t]+from[ \t]", re.IGNORECASE)


@dataclass(frozen=True)
class ResearchSettings:
    """The ``[governor.research]`` table; ``lane`` empty means no research step."""

    lane: str = ""
    group: str = ""  # the queue group the research task goes to; empty: a running group of the lane
    command: str = ""  # the research lane's command, with {task_dir} {brief} {request} {report} {log_dirs}
    log_dirs: tuple[str, ...] = ()  # the folders the research may read, as the owner listed them
    mode: str = "hold"  # hold: the task waits for its research; note: it does not
    on_failure: str = "hold"  # hold | release, when every attempt failed
    attempts: int = DEFAULT_ATTEMPTS
    attach: bool = True  # put RESEARCH.md into the brief before the release
    max_chars: int = DEFAULT_MAX_CHARS  # of RESEARCH.md put into the brief; the file keeps the rest

    @property
    def enabled(self) -> bool:
        return bool(self.lane)


def research_from_table(table: Any, lanes: Sequence[str], groups: Mapping[str, str], root: Path,
                        problems: list[str]) -> ResearchSettings:
    """Read and validate ``[governor.research]``::

        [governor.research]
        lane = "gemini"                 # the lane that researches; empty or absent: no research step
        command = 'research-cli --task-dir {task_dir} --prompt-file {request} --out {report} {log_dirs}'
        log_dirs = ["logs", "/var/log/agents"]   # folders it may read; relative to trefoil.toml
        group = ""                      # a queue group of that lane; empty: the first running one
        mode = "hold"                   # hold | note
        on_failure = "hold"             # hold | release, once every attempt failed
        attempts = 2
        attach = true                   # put RESEARCH.md into the brief
        max_chars = 8000
    """
    if table is None:
        return ResearchSettings()
    if not isinstance(table, Mapping):
        problems.append("[governor.research] must be a table")
        return ResearchSettings()
    known = {"lane", "group", "command", "log_dirs", "mode", "on_failure", "attempts", "attach", "max_chars"}
    problems.extend(f"[governor.research] unknown key {key!r}" for key in table if key not in known)
    lane = table.get("lane", "")
    if not isinstance(lane, str):
        problems.append("[governor.research] lane must name a lane")
        lane = ""
    lane = lane.strip()
    if not lane:
        return ResearchSettings()
    if lane not in lanes:
        problems.append(f"[governor.research] lane names an unknown lane {lane!r}")
    group = table.get("group", "")
    if not isinstance(group, str):
        problems.append("[governor.research] group must name a queue group")
        group = ""
    group = group.strip()
    if group and groups.get(group) != lane:
        problems.append(f"[governor.research] group {group!r} must be a [governor.groups] group of lane {lane!r}")
    if not any(mapped == lane for mapped in groups.values()):
        problems.append(f"[governor.research] no [governor.groups] group runs lane {lane!r}")
    command = table.get("command", "")
    if not isinstance(command, str) or not command.strip():
        problems.append("[governor.research] command must be the research lane's command")
        command = ""
    else:
        unknown = sorted({name for name in _PLACEHOLDER.findall(command) if name not in PLACEHOLDERS})
        if unknown:
            problems.append(f"[governor.research] command has unknown placeholders: {', '.join(unknown)} "
                            f"(known: {', '.join('{' + name + '}' for name in PLACEHOLDERS)})")
        if "{report}" not in command and "{request}" not in command:
            problems.append("[governor.research] command must pass {request} or {report}, so the research lane "
                            "knows what to read and where to write")
    log_dirs = table.get("log_dirs", [])
    if not isinstance(log_dirs, list) or not all(isinstance(item, str) and item.strip() for item in log_dirs):
        problems.append("[governor.research] log_dirs must be a list of folders")
        log_dirs = []
    if not log_dirs:
        problems.append("[governor.research] log_dirs must list the folders the research may read; "
                        "nothing is read that the owner did not list")
    dirs = tuple(str(Path(item.strip()) if Path(item.strip()).is_absolute() else (root / item.strip()))
                 for item in log_dirs)
    mode = table.get("mode", "hold")
    if mode not in MODES:
        problems.append(f"[governor.research] mode must be one of: {', '.join(MODES)}")
        mode = "hold"
    on_failure = table.get("on_failure", "hold")
    if on_failure not in FAILURE_MODES:
        problems.append(f"[governor.research] on_failure must be one of: {', '.join(FAILURE_MODES)}")
        on_failure = "hold"
    attempts = table.get("attempts", DEFAULT_ATTEMPTS)
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 5:
        problems.append("[governor.research] attempts must be a whole number from 1 to 5")
        attempts = DEFAULT_ATTEMPTS
    attach_ = table.get("attach", True)
    if not isinstance(attach_, bool):
        problems.append("[governor.research] attach must be true or false")
        attach_ = True
    max_chars = table.get("max_chars", DEFAULT_MAX_CHARS)
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not 500 <= max_chars <= 100_000:
        problems.append("[governor.research] max_chars must be a whole number from 500 to 100000")
        max_chars = DEFAULT_MAX_CHARS
    return ResearchSettings(lane=lane, group=group, command=command.strip(), log_dirs=dirs, mode=mode,
                            on_failure=on_failure, attempts=attempts, attach=attach_, max_chars=max_chars)


def is_research_label(label: str | None) -> bool:
    """A research task's label (``-rs``), also when a lane declined it and it was copied (``-rs-rr``)."""
    return bool(label) and _RESEARCH_LABEL.search(label or "") is not None


def research_label(label: str) -> str:
    return f"{label}{LABEL_SUFFIX}"


def without_block(brief: str) -> str:
    """The brief without the research block the governor put in it."""
    return _BLOCK.sub("", (brief or "").replace("\r\n", "\n"))


def brief_fingerprint(brief: str) -> str:
    """Stable across the research block: research runs again only when the brief itself changes."""
    text = " ".join(without_block(brief).split())
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def request_text(owner_words: str | None, brief_path: Path, log_dirs: Sequence[str], report_path: Path,
                 lane: str) -> str:
    """The research brief: the owner's words first, as in every handed-on brief, then the task."""
    lines = []
    if owner_words:
        lines += [f"Owner's request, verbatim: {owner_words}", ""]
    lines += [
        "# Research before the run",
        "",
        f"You are the research lane ({lane}). Another lane will do the task in `{brief_path.name}`; "
        "you do not do it and you change nothing.",
        "",
        "## Read",
        f"- The brief: `{brief_path}`",
        "- These folders, read only, and nothing outside them:",
        *[f"  - `{item}`" for item in log_dirs],
        "",
        "## Look for",
        "- Earlier work in those folders that this task can reuse: code, scripts, results, decisions. "
        "Name each place.",
        "- Points the brief's analysis or breakdown missed, or got wrong, judged against the owner's words.",
        "- Nothing else: no plan of your own, no rewrite of the owner's words.",
        "",
        "## Write",
        f"Write `{report_path}` with three sections: `## Reusable`, `## Missed` and `## Sources` "
        "(the files you read). Write `none` under a section with nothing in it. Leave out passwords, keys, "
        "tokens and personal data you come across.",
        "",
    ]
    return "\n".join(lines)


def _quote(value: str) -> str:
    return subprocess.list2cmdline([value]) if os.name == "nt" else shlex.quote(value)


def fill_command(template: str, values: Mapping[str, Any]) -> str:
    """The research command with its placeholders filled and quoted; ``log_dirs`` is a list."""

    def one(match: re.Match[str]) -> str:
        value = values.get(match.group(1), "")
        if isinstance(value, (list, tuple)):
            return " ".join(_quote(str(item)) for item in value)
        return _quote(str(value))

    return _PLACEHOLDER.sub(one, template)


def attach(brief: str, lane: str, report: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """The brief with the research report in its marked block, right after the owner's words
    and the ``## Analysis from`` sections (before the first other heading); an earlier block
    is replaced. The front matter and every other line stay as they are."""
    text = without_block(brief)
    report = (report or "").strip() or "none"
    if len(report) > max_chars:
        report = report[:max_chars].rstrip() + f"\n\n(cut at {max_chars} characters; the rest is in {REPORT_FILE})"
    block = f"{BLOCK_BEGIN}\n## Research from {lane} (before this run)\n{report}\n{BLOCK_END}\n\n"
    lines = text.split("\n")
    start = 0
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        start = end + 1 if end is not None else 0
    owner = next((i for i in range(start, len(lines)) if _LABEL.match(lines[i])), None)
    begin = owner + 1 if owner is not None else start
    at = next((i for i in range(begin, len(lines)) if _HEADING.match(lines[i]) and not _ANALYSIS.match(lines[i])),
              None)
    if at is None or owner is None:
        # no owner's words to follow: the block goes before the first heading of the body
        at = next((i for i in range(start, len(lines)) if _HEADING.match(lines[i])), len(lines)) if owner is None else at
    if at is None:
        return text.rstrip("\n") + "\n\n" + block.rstrip("\n") + "\n"
    head = "\n".join(lines[:at]).rstrip("\n")
    tail = "\n".join(lines[at:])
    return (head + "\n\n" if head else "") + block + tail
