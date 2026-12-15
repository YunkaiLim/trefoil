"""Acceptance debt: finished work that nobody has reviewed.

A queue can look healthy while finished tasks pile up unread. ``[report] debt_minutes`` sets
how long a finished task of a governed group may wait before it counts as debt. A task is
accepted when

- its task folder holds a review marker: a file matching one of ``debt_markers`` (default
  ``REVIEWED*.md``) that was written after the task's run started, or
- the decision log has an outcome row for it that says so: ``event = "outcome"`` with
  ``accepted = true``, written at or after the task ended.

The run loop writes one ``event = "debt"`` row per task per episode and sends one short
report for the tasks that are new in a tick; the owner report lists everything that is still
unreviewed. ``debt_repos`` adds the open pull requests of the named repositories to the owner
report, read with the ``gh`` command line tool; when that cannot be run (no tool, no network,
no access) the report says so in one line and carries on.

Everything here only reads: the queue's task list, the task folders, the decision log and,
when asked, ``gh pr list``. Nothing is changed anywhere.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from trefoil.executors.pueue import DONE, ExternalTask
from trefoil.timeutil import from_iso, to_iso

EVENT = "debt"  # the decision-log row the governor writes once per task per episode
DEFAULT_MARKERS = ("REVIEWED*.md",)
KEYS = ("debt_minutes", "debt_markers", "debt_repos")
PR_LIMIT = 100  # open pull requests read per repository
PR_TIMEOUT_S = 10.0  # per repository; the report waits this long at most
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.][A-Za-z0-9_.-]*$")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class DebtSettings:
    """The ``debt_*`` keys of ``[report]``."""

    minutes: float = 0.0  # a finished task unreviewed for longer than this is debt; 0 = off
    markers: tuple[str, ...] = DEFAULT_MARKERS  # globs in the task folder; one match means reviewed
    repos: tuple[str, ...] = ()  # owner/name: their open pull requests go into the owner report

    @property
    def enabled(self) -> bool:
        return self.minutes > 0


def settings_from_table(table: Mapping[str, Any], problems: list[str]) -> DebtSettings:
    values: dict[str, Any] = {}
    if "debt_minutes" in table:
        value = table["debt_minutes"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            problems.append("[report] debt_minutes must be a number of 0 or more (0 turns the debt list off)")
        else:
            values["minutes"] = float(value)
    if "debt_markers" in table:
        value = table["debt_markers"]
        if not isinstance(value, list) or not value or not all(isinstance(item, str) and _marker_ok(item) for item in value):
            problems.append("[report] debt_markers must be a non-empty list of file name globs inside the task folder "
                            "(no absolute path and no '..')")
        else:
            values["markers"] = tuple(item.strip().replace("\\", "/") for item in value)
    if "debt_repos" in table:
        value = table["debt_repos"]
        if not isinstance(value, list) or not all(isinstance(item, str) and _REPO.match(item.strip()) for item in value):
            problems.append("[report] debt_repos must be a list of repositories written as owner/name")
        else:
            values["repos"] = tuple(dict.fromkeys(item.strip() for item in value))
    return DebtSettings(**values)


def _marker_ok(pattern: str) -> bool:
    text = pattern.strip().replace("\\", "/")
    return bool(text) and not text.startswith(("/", "~")) and not re.match(r"^[A-Za-z]:", text) \
        and ".." not in text.split("/")


@dataclass(frozen=True)
class DebtItem:
    """One finished task nobody has accepted yet."""

    task: int
    group: str
    lane: str
    end: datetime
    minutes: float  # since it finished
    result: str  # the queue's own word for how it ended
    folder: str  # as shown to the owner; "" when the task has no task folder
    label: str | None = None

    @property
    def key(self) -> tuple[int, str]:
        """The task and the end of this run: a task id used again later is a new item."""
        return self.task, to_iso(self.end)

    def describe(self) -> str:
        name = f" ({self.label})" if self.label else ""
        where = f"no review marker in {self.folder}" if self.folder else "it has no task folder for a review marker"
        return (f"task {self.task}{name} on lane {self.lane} finished {to_iso(self.end)} ({self.result}), "
                f"unreviewed for {self.minutes:.0f} min: {where}")

    def to_dict(self) -> dict[str, Any]:
        return {"task": self.task, "group": self.group, "lane": self.lane, "label": self.label, "end": to_iso(self.end),
                "minutes": round(self.minutes, 1), "result": self.result, "folder": self.folder,
                "message": self.describe()}


def accepted_rows(records: Iterable[Mapping[str, Any]]) -> dict[int, datetime]:
    """Task id -> the newest time an outcome row accepted it (``event = "outcome"``,
    ``accepted = true``), whichever mode or tool wrote the row."""
    found: dict[int, datetime] = {}
    for record in records:
        if record.get("event") != "outcome" or record.get("accepted") is not True:
            continue
        task, at = record.get("task"), record.get("at")
        if isinstance(task, bool) or not isinstance(task, (int, str)) or not isinstance(at, str):
            continue
        try:
            number, moment = int(task), from_iso(at)
        except ValueError:
            continue
        if number not in found or moment > found[number]:
            found[number] = moment
    return found


def has_marker(folder: Path, markers: Sequence[str], since: datetime | None = None) -> bool:
    """Whether the task folder holds a review marker. A marker last written before ``since``
    (the start of the task's run) belongs to an earlier round in the same folder and does not
    count. An unreadable folder has no marker."""
    for pattern in markers:
        try:
            matches = sorted(folder.glob(pattern))
        except (OSError, ValueError, NotImplementedError):
            continue
        for path in matches:
            try:
                if not path.is_file():
                    continue
                written = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            if since is None or written >= since:
                return True
    return False


def unaccepted(
    tasks: Iterable[ExternalTask],
    groups: Mapping[str, str],
    now: datetime,
    settings: DebtSettings,
    *,
    folder_of: Callable[[ExternalTask], Path | None],
    accepted: Mapping[int, datetime] | None = None,
    show: Callable[[Path], str] = str,
) -> list[DebtItem]:
    """Finished tasks of governed groups that ended more than ``debt_minutes`` ago and are
    not accepted, oldest first. ``folder_of`` finds a task's folder (``None``: it has none);
    ``accepted`` comes from ``accepted_rows``. Empty when the debt list is off."""
    if not settings.enabled:
        return []
    items: list[DebtItem] = []
    for task in tasks:
        lane = groups.get(task.group)
        if lane is None or task.status != DONE or task.end is None:
            continue
        minutes = (now - task.end).total_seconds() / 60.0
        if minutes <= settings.minutes:
            continue
        row = (accepted or {}).get(task.id)
        if row is not None and row >= task.end:
            continue
        folder = folder_of(task)
        if folder is not None and has_marker(folder, settings.markers, task.start):
            continue
        items.append(DebtItem(task.id, task.group, lane, task.end, minutes, task.describe(),
                              show(folder) if folder is not None else "", task.label))
    return sorted(items, key=lambda item: (item.end, item.task))


# -- open pull requests (owner report only) ---------------------------------------------------


@dataclass(frozen=True)
class PullRequest:
    repo: str
    number: int
    title: str
    created: datetime
    minutes: float  # open for
    url: str = ""
    draft: bool = False

    def describe(self) -> str:
        draft = ", draft" if self.draft else ""
        return f"{self.repo}#{self.number} open for {_age(self.minutes)}{draft}: {self.title}"

    def to_dict(self) -> dict[str, Any]:
        return {"repo": self.repo, "number": self.number, "title": self.title, "created": to_iso(self.created),
                "minutes": round(self.minutes, 1), "url": self.url, "draft": self.draft}


def open_pull_requests(
    repos: Sequence[str],
    now: datetime,
    minutes: float = 0.0,
    run: Callable[..., Any] | None = None,
) -> tuple[list[PullRequest], list[str]]:
    """Open pull requests of ``repos`` that have been open for more than ``minutes``, oldest
    first, and one note per repository that could not be read. Read-only: one
    ``gh pr list`` call per repository. A missing tool, no network, no access, a timeout or
    an answer that is not the expected JSON all end in a note, never in an error."""
    run = run or subprocess.run
    found: list[PullRequest] = []
    notes: list[str] = []
    for repo in repos:
        command = ["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", str(PR_LIMIT),
                   "--json", "number,title,createdAt,url,isDraft"]
        try:
            done = run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=PR_TIMEOUT_S, creationflags=_NO_WINDOW)
        except FileNotFoundError:
            notes.append(f"open pull requests of {repo} were not read: the gh command was not found")
            continue
        except subprocess.TimeoutExpired:
            notes.append(f"open pull requests of {repo} were not read: gh did not answer in {PR_TIMEOUT_S:.0f} s")
            continue
        except OSError as exc:
            notes.append(f"open pull requests of {repo} were not read: {exc}")
            continue
        if getattr(done, "returncode", 1) != 0:
            first = (str(getattr(done, "stderr", "") or "").strip().splitlines() or ["no message"])[0]
            notes.append(f"open pull requests of {repo} were not read: gh exited {getattr(done, 'returncode', '?')} ({first[:200]})")
            continue
        try:
            rows = json.loads(getattr(done, "stdout", "") or "[]")
        except ValueError:
            rows = None
        if not isinstance(rows, list):
            notes.append(f"open pull requests of {repo} were not read: gh did not answer with a JSON list")
            continue
        for row in rows:
            item = _pull_request(repo, row, now)
            if item is not None and item.minutes > minutes:
                found.append(item)
    return sorted(found, key=lambda item: (item.created, item.repo, item.number)), notes


def _pull_request(repo: str, row: Any, now: datetime) -> PullRequest | None:
    if not isinstance(row, Mapping):
        return None
    number, created = row.get("number"), row.get("createdAt")
    if isinstance(number, bool) or not isinstance(number, int) or not isinstance(created, str):
        return None
    try:
        moment = from_iso(created)
    except ValueError:
        return None
    title = " ".join(str(row.get("title") or "").split())[:120]  # someone else's text: one clipped line
    url = row.get("url") if isinstance(row.get("url"), str) and str(row.get("url")).startswith("https://") else ""
    return PullRequest(repo, number, title, moment, max(0.0, (now - moment).total_seconds() / 60.0), url,
                       row.get("isDraft") is True)


def _age(minutes: float) -> str:
    return f"{minutes:.0f} min" if minutes < 120 else f"{minutes / 60.0:.0f} h"


# -- text -------------------------------------------------------------------------------------


def render(items: Sequence[DebtItem], pulls: Sequence[PullRequest] = (), notes: Sequence[str] = (),
           limit: int = 0) -> list[str]:
    """The owner report's section, as Markdown lines."""
    lines = [f"## Unreviewed ({len(items) + len(pulls)})"]
    shown = [f"- {item.describe()}" for item in items] + [f"- {pull.describe()}" for pull in pulls]
    if limit and len(shown) > limit:
        shown = [*shown[:limit], f"- and {len(shown) - limit} more"]
    lines += shown or ["- none"]
    lines += [f"- {note}" for note in notes]
    return lines
