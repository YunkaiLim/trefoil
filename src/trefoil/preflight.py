"""Executor preflight: the short note an executor writes before its first edit.

The protocol is ``seats/PREFLIGHT.md``. The note has four parts and a verdict::

    # Preflight
    ## Understood
    The goal in my words, and the checks I will run: `uv run pytest -q` exits 0.
    ## Risks
    - "retry twice" vs `client.py:40` already retries once -> I read it as two retries in total.
    ## Missing
    - none
    ## Plan
    1. Add the retry loop in `src/upload/client.py`.
    2. Add a test for two timeouts.
    ## Verdict
    go

``parse_preflight(text)`` reads it (headings or ``Label: text`` lines, English or
Chinese labels) and raises ``PreflightError`` listing every problem. ``gate`` and
``check_folder`` require a valid note from executor jobs: ``go`` passes; ``blocked: <why>``
holds the job for the commander; a missing, stale or malformed note fails.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from trefoil.timeutil import to_iso

__all__ = [
    "MAX_LINES", "PREFLIGHT_FILE", "STATUSES", "TRIGGERS", "Preflight", "PreflightError", "PreflightGate",
    "check_folder", "gate", "parse_preflight",
]  # fmt: skip

PREFLIGHT_FILE = "PREFLIGHT.md"
STATUSES = ("go", "blocked")
MAX_LINES = 20
# The only reasons to stop at preflight (seats/PREFLIGHT.md); anything else is a risk to note and carry on.
TRIGGERS = (
    "the brief contradicts itself on the target or the Done list",
    "Done cannot be checked and no reasonable check can be inferred",
    "a write path is locked by another job",
    "a required input, access or tool is missing",
    "the work needs an ask-first action or would cross a hard limit",
    "evidence shows the premise is false (the bug does not reproduce, or the goal is already met)",
)

_PARTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("understood", ("understood", "what i understood", "my understanding", "understanding", "goal in my words", "理解")),
    ("risks", ("risks", "risk", "concerns", "concern", "风险", "顾虑")),
    ("missing", ("missing", "missing inputs", "missing input", "缺少", "缺失")),
    ("plan", ("plan", "my plan", "计划")),
    ("verdict", ("verdict", "status", "decision", "结论")),
)
_LABELS = {item: key for key, items in _PARTS for item in items}
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_LABEL = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*|__)?([^:：*_\n]{2,30}?)(?:\*\*|__)?\s*[:：]\s*(.*)$")
_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.*)$")
_NONE = re.compile(r"^(?:none|nothing|no(?:ne)?\s+known|n/?a|-|无|没有)\.?$", re.IGNORECASE)
_GO = re.compile(r"^(?:\*\*)?go(?:[- ]with[- ]notes)?(?:\*\*)?\s*(?:[.:：,(-].*)?$", re.IGNORECASE)
_BLOCKED = re.compile(r"^(?:\*\*)?(?:blocked|hold)(?:\*\*)?\b\s*[:：(\-—]?\s*(.*?)\)?\s*$", re.IGNORECASE)
_EVIDENCE = re.compile(r"[\"“'‘「`]|->|→|\b\w[\w./-]*:\d+\b|\bexit(?:s|ed)?\b|\boutput\b", re.IGNORECASE)


class PreflightError(ValueError):
    """Raised with every problem found in one preflight note."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class Preflight:
    status: str  # go | blocked
    understood: str
    risks: tuple[str, ...]
    missing: tuple[str, ...]
    plan: tuple[str, ...]
    reason: str = ""  # why it is blocked
    notes: tuple[str, ...] = ()  # departures from the protocol that do not block: length, risks without evidence

    @property
    def go(self) -> bool:
        return self.status == "go"

    @property
    def blocked(self) -> bool:
        return self.status == "blocked"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status, "understood": self.understood, "risks": list(self.risks),
            "missing": list(self.missing), "plan": list(self.plan), "reason": self.reason, "notes": list(self.notes),
        }  # fmt: skip


def parse_preflight(text: str) -> Preflight:
    """Read a preflight note. Raises ``PreflightError`` listing every problem."""
    lines = (text or "").lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    parts: dict[str, list[str]] = {}
    current: str | None = None
    for line in lines:
        heading = _HEADING.match(line)
        if heading:
            current = _part(heading.group(1))
            if current is not None:
                parts.setdefault(current, [])
            continue
        label = _LABEL.match(line)
        if label and _part(label.group(1)) is not None:
            current = _part(label.group(1))
            parts.setdefault(current, [])
            if label.group(2).strip():
                parts[current].append(label.group(2).strip())
            continue
        if current is not None and line.strip():
            parts[current].append(line.rstrip())

    problems: list[str] = []
    status, reason = _verdict(parts, lines, problems)
    understood = " ".join(line.strip() for line in parts.get("understood", [])).strip()
    if "understood" not in parts:
        problems.append("no Understood part: say the goal in your own words and the checks you will run")
    elif not understood:
        problems.append("the Understood part is empty")
    for key, advice in (("risks", "write 'none' if there are none"), ("missing", "write 'none' if nothing is missing")):
        if key not in parts:
            problems.append(f"no {key.capitalize()} part ({advice})")
    if "plan" not in parts:
        problems.append("no Plan part")
    risks = _items(parts.get("risks", []))
    missing = _items(parts.get("missing", []))
    plan = _items(parts.get("plan", []))
    if status == "go" and "plan" in parts and not plan:
        problems.append("the verdict is go but the Plan part is empty")
    if problems:
        raise PreflightError(problems)

    notes: list[str] = []
    length = sum(1 for line in lines if line.strip())
    if length > MAX_LINES:
        notes.append(f"{length} lines; the protocol asks for {MAX_LINES} or fewer")
    for risk in risks:
        if not _EVIDENCE.search(risk):
            notes.append(f"risk without a quote or evidence: {risk[:70]!r}")
    return Preflight(status, understood, risks, missing, plan, reason, tuple(notes))


def _part(label: str) -> str | None:
    name = re.sub(r"[*_`]", "", label).strip().lower()
    name = re.sub(r"^\d+[.)]\s*", "", name)
    return _LABELS.get(" ".join(name.split()))


def _items(lines: list[str]) -> tuple[str, ...]:
    items: list[str] = []
    for line in lines:
        match = _ITEM.match(line)
        if match:
            items.append(match.group(1).strip())
        elif items and line.startswith((" ", "\t")):
            items[-1] = f"{items[-1]} {line.strip()}"
        else:
            items.append(line.strip())
    return tuple(item for item in items if item and not _NONE.match(item))


def _verdict(parts: dict[str, list[str]], lines: list[str], problems: list[str]) -> tuple[str, str]:
    if "verdict" in parts:
        value = next((line.strip() for line in parts["verdict"] if line.strip()), "")
        if not value:
            problems.append("the Verdict part is empty: write 'go' or 'blocked: <why>'")
            return "", ""
    else:
        value = next((line.strip() for line in reversed(lines) if line.strip()), "")
        if not (_GO.match(value) or _BLOCKED.match(value)):
            problems.append("no verdict: end with 'go' or 'blocked: <why>'")
            return "", ""
    value = value.lstrip("-* ").strip()
    if _GO.match(value):
        return "go", ""
    blocked = _BLOCKED.match(value)
    if blocked:
        reason = blocked.group(1).strip()
        if not reason:
            problems.append("the verdict is blocked but gives no reason: write 'blocked: <trigger>: <why>'")
        return "blocked", reason
    problems.append(f"the verdict must be 'go' or 'blocked: <why>' (got {value[:40]!r})")
    return "", ""


# -- the gate ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class PreflightGate:
    required: bool  # only the executor seat must write a preflight note
    passed: bool
    detail: str
    held: bool = False  # the note says blocked: hold the job for the commander rather than fail it
    preflight: Preflight | None = None
    problems: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "required": self.required, "passed": self.passed, "held": self.held, "detail": self.detail,
            "problems": list(self.problems), "preflight": self.preflight.to_dict() if self.preflight else None,
        }  # fmt: skip


def gate(
    seat: str | None,
    text: str | None,
    *,
    written_at: datetime | None = None,
    started_at: datetime | None = None,
) -> PreflightGate:
    """Judge a job's preflight note. Pure: ``text`` is the note (``None`` when there is none),
    ``written_at`` when it was last written and ``started_at`` when the run began; a note
    older than the run is from an earlier run and does not count."""
    if seat != "executor":
        return PreflightGate(required=False, passed=True, detail="a preflight note is required of the executor seat only")
    if text is None:
        return PreflightGate(True, False, f"{PREFLIGHT_FILE} is missing; the executor writes it before its first edit")
    if written_at is not None and started_at is not None and written_at < started_at:
        return PreflightGate(True, False, f"{PREFLIGHT_FILE} predates this run (written {to_iso(written_at)}, "
                                          f"run started {to_iso(started_at)})")
    try:
        note = parse_preflight(text)
    except PreflightError as exc:
        return PreflightGate(True, False, f"{PREFLIGHT_FILE} does not follow the protocol: " + "; ".join(exc.problems),
                             problems=tuple(exc.problems))
    if note.blocked:
        return PreflightGate(True, False, f"preflight says blocked: {note.reason}; the commander answers with a new "
                                          f"brief version or a written decision", held=True, preflight=note)
    detail = "preflight says go" + (f" ({len(note.notes)} note(s): {'; '.join(note.notes)})" if note.notes else "")
    return PreflightGate(True, True, detail, preflight=note)


def check_folder(seat: str | None, folder: Path, *, started_at: datetime | None = None) -> PreflightGate:
    """``gate`` for the note in a task folder (``<folder>/PREFLIGHT.md``)."""
    if seat != "executor":
        return gate(seat, None)
    path = Path(folder) / PREFLIGHT_FILE
    if not path.is_file():
        return gate(seat, None)
    try:
        text = path.read_text(encoding="utf-8-sig")
        written_at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except (OSError, UnicodeError) as exc:
        return PreflightGate(True, False, f"cannot read {path}: {exc}")
    return gate(seat, text, written_at=written_at, started_at=started_at)
