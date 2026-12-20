"""Known failing tests for the ``test_report`` gate check (DESIGN.md, "Acceptance gate").

A baseline file lists tests that are known to fail, each with a reason and the date it
was added. With a baseline, the check fails only on failures that are not listed, and
says which known failures still fail, which now pass, and which have been listed for
too long. A baseline covers a plain test failure and nothing else: an error (a crash),
a timeout, an unreadable report and a report without tests fail the check as before.

The file is TOML::

    [[known]]
    id = "tests.test_levels::test_level_07_loads"
    reason = "fixture data is broken; owner: content team"
    added = 2026-01-05

A test id is the case's ``classname`` and ``name`` joined by ``::`` (the name alone when
there is no classname).
"""

from __future__ import annotations

import re
import tomllib
import xml.etree.ElementTree as ElementTree
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

DEFAULT_STALE_DAYS = 14
MAX_BASELINE_BYTES = 5 * 1024 * 1024
SHOWN = 20  # test ids named per list in the check's detail

PASSED, FAILED, ERROR, SKIPPED = "passed", "failed", "error", "skipped"
_TIMEOUT = re.compile(r"time[d]?[ _-]?out", re.IGNORECASE)


class BaselineError(ValueError):
    """The baseline file cannot be used. ``problems`` lists every reason."""

    def __init__(self, problems: Sequence[str]):
        super().__init__("; ".join(problems))
        self.problems = list(problems)


@dataclass(frozen=True)
class Case:
    id: str
    outcome: str  # passed | failed | error | skipped; a timeout is an error


@dataclass(frozen=True)
class Known:
    id: str
    reason: str
    added: date


def case_id(classname: str | None, name: str | None) -> str:
    classname, name = (classname or "").strip(), (name or "").strip()
    return f"{classname}::{name}" if classname and name else (name or classname)


def cases(root: ElementTree.Element) -> list[Case]:
    """Every ``testcase`` of a parsed JUnit report. A case with an ``error`` child, or a
    ``failure`` whose type or message says it timed out, is an error: something a baseline
    never covers."""
    found = []
    for case in root.iter("testcase"):
        children = {child.tag: child for child in case}
        if "error" in children:
            outcome = ERROR
        elif "failure" in children:
            failure = children["failure"]
            said = f"{failure.get('type') or ''} {failure.get('message') or ''}"
            outcome = ERROR if _TIMEOUT.search(said) else FAILED
        elif "skipped" in children:
            outcome = SKIPPED
        else:
            outcome = PASSED
        found.append(Case(case_id(case.get("classname"), case.get("name")), outcome))
    return found


def load(path: Path, today: date) -> list[Known]:
    """Read a baseline file. Raises ``BaselineError`` listing every problem: an entry
    without an id, a reason or an added date, a date in the future, or a duplicate id."""
    try:
        if path.stat().st_size > MAX_BASELINE_BYTES:
            raise BaselineError(["the baseline file is larger than 5 MB"])
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise BaselineError([f"cannot read the baseline file: {exc.strerror or exc}"]) from exc
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise BaselineError([f"the baseline file is not valid TOML: {exc}"]) from exc
    problems: list[str] = []
    for key in data:
        if key != "known":
            problems.append(f"unknown key {key!r} (the file holds [[known]] entries)")
    entries = data.get("known", [])
    if not isinstance(entries, list):
        raise BaselineError([*problems, "known must be a list of [[known]] entries"])
    known: list[Known] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries, start=1):
        where = f"entry {index}"
        if not isinstance(entry, dict):
            problems.append(f"{where} must be a table")
            continue
        name = entry.get("id")
        if not isinstance(name, str) or not name.strip():
            problems.append(f"{where} needs an id")
            continue
        name = name.strip()
        where = f"entry {index} ({name})"
        for key in entry:
            if key not in ("id", "reason", "added"):
                problems.append(f"{where} has the unknown key {key!r}")
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            problems.append(f"{where} needs a reason")
        added = _date(entry.get("added"))
        if added is None:
            problems.append(f"{where} needs an added date (YYYY-MM-DD)")
        elif added > today:
            problems.append(f"{where} has an added date in the future ({added.isoformat()})")
        if name in seen:
            problems.append(f"{where} is listed twice")
        seen.add(name)
        if isinstance(reason, str) and reason.strip() and added is not None and added <= today:
            known.append(Known(name, reason.strip(), added))
    if problems:
        raise BaselineError(problems)
    return known


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class Comparison:
    passed: int
    skipped: int
    new_failures: tuple[str, ...]  # failed and not in the baseline
    errors: tuple[str, ...]  # crashed or timed out; never covered
    still_failing: tuple[str, ...]  # in the baseline and failed
    fixed: tuple[str, ...]  # in the baseline and passed
    not_run: tuple[str, ...]  # in the baseline, and skipped or not in the report
    stale: tuple[Known, ...]  # in the baseline for more than ``stale_days``
    stale_days: int

    @property
    def failed(self) -> int:
        return len(self.new_failures) + len(self.errors) + len(self.still_failing)

    @property
    def ok(self) -> bool:
        return not self.new_failures and not self.errors

    def detail(self) -> str:
        parts = [f"{self.passed} passed, {self.failed} failed, {self.skipped} skipped"]
        if self.new_failures:
            parts.append(f"{len(self.new_failures)} new failure(s) not in the baseline: {_names(self.new_failures)}")
        if self.errors:
            parts.append(f"{len(self.errors)} error(s) or timeout(s), which a baseline never covers: {_names(self.errors)}")
        if self.still_failing:
            parts.append(f"{len(self.still_failing)} known failure(s) still failing: {_names(self.still_failing)}")
        if self.fixed:
            parts.append(f"fixed, remove from baseline: {_names(self.fixed)}")
        if self.not_run:
            parts.append(f"in the baseline but not run: {_names(self.not_run)}")
        if self.stale:
            shown = _names([f"{item.id} (added {item.added.isoformat()})" for item in self.stale])
            parts.append(f"stale, owner needed (in the baseline for more than {self.stale_days} days): {shown}")
        return "; ".join(parts)


def compare(found: Sequence[Case], known: Sequence[Known], today: date, stale_days: int = DEFAULT_STALE_DAYS) -> Comparison:
    """Sort the report's cases against the baseline. A test id that appears more than once
    in the report counts once, with its worst outcome (error, then failed, passed, skipped)."""
    rank = {ERROR: 3, FAILED: 2, PASSED: 1, SKIPPED: 0}
    outcome: dict[str, str] = {}
    for case in found:
        if case.id not in outcome or rank[case.outcome] > rank[outcome[case.id]]:
            outcome[case.id] = case.outcome
    listed = {item.id for item in known}
    return Comparison(
        passed=sum(case.outcome == PASSED for case in found),
        skipped=sum(case.outcome == SKIPPED for case in found),
        new_failures=tuple(sorted(name for name, result in outcome.items() if result == FAILED and name not in listed)),
        errors=tuple(sorted(name for name, result in outcome.items() if result == ERROR)),
        still_failing=tuple(sorted(name for name in listed if outcome.get(name) == FAILED)),
        fixed=tuple(sorted(name for name in listed if outcome.get(name) == PASSED)),
        not_run=tuple(sorted(name for name in listed if outcome.get(name) in (None, SKIPPED))),
        stale=tuple(sorted((item for item in known if (today - item.added).days > stale_days), key=lambda item: item.id)),
        stale_days=stale_days,
    )


def starter(found: Sequence[Case], today: date, reason: str = "") -> tuple[str, int, int]:
    """``(text, listed, left out)``: a baseline file listing the report's plain failures,
    added today. Errors and timeouts are left out and counted. With an empty ``reason`` the
    file is not usable until someone writes one for every entry: the gate refuses an entry
    without a reason."""
    failing = sorted({case.id for case in found if case.outcome == FAILED})
    left_out = len({case.id for case in found if case.outcome == ERROR})
    lines = [
        "# Known failing tests for the test_report gate check.",
        "# The gate fails only on failures that are not listed here. Errors and timeouts always fail.",
        "# Every entry needs a reason (say why it is known and who owns it) and the date it was added.",
        "# Remove an entry when its test passes again.",
    ]
    for name in failing:
        lines += ["", "[[known]]", f"id = {_toml_string(name)}", f"reason = {_toml_string(reason)}",
                  f"added = {today.isoformat()}"]
    return "\n".join(lines) + "\n", len(failing), left_out


def _toml_string(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    escaped = "".join(char if char >= " " and char != "\x7f" else f"\\u{ord(char):04x}" for char in escaped)
    return f'"{escaped}"'


def _names(names: Sequence[str]) -> str:
    shown = ", ".join(names[:SHOWN])
    return shown + (f" and {len(names) - SHOWN} more" if len(names) > SHOWN else "")
