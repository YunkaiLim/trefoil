"""What the v1.2 records take from a finished governed task (REQUIREMENTS "v1.2 owner
requirements", CREW.md). ``wiring.FinishedTasks`` calls ``finished`` once per finished task,
in run mode only, after the outcome is known. Each part writes to its own ledger and returns
notes for the decision log; a part that fails becomes a note and never changes the outcome.
Nothing here touches the queue or a process."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from trefoil import channel, reclaim
from trefoil.config import Config


def work_name(config: Config, task: Any, profile: Any) -> str:
    """The work a task is a version of: the card's ``work``, else its ``id``, else the task
    folder (stable across resubmissions and reroute copies), else the label."""
    card = getattr(profile, "card", None) or {}
    for key in ("work", "id"):
        value = card.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    folder = getattr(profile, "folder", None)
    if folder is not None:
        try:
            return Path(folder).resolve().relative_to(Path(config.root).resolve()).as_posix()
        except ValueError:
            return str(folder)
    return getattr(task, "label", "") or f"task-{getattr(task, 'id', '')}"


def finished(config: Config, task: Any, profile: Any, outcome: Any, answer: str, now: datetime) -> list[str]:
    notes: list[str] = []
    for part in (_version, _channel):
        try:
            notes.extend(part(config, task, profile, outcome, answer, now))
        except Exception as exc:  # noqa: BLE001 - a record that cannot be written must not change the outcome
            notes.append(f"{part.__name__.lstrip('_')} record not written: {type(exc).__name__}: {exc}")
    return notes


def _version(config: Config, task: Any, profile: Any, outcome: Any, answer: str, now: datetime) -> list[str]:
    """A run that lists what it produced in ``OUTPUTS.txt`` is recorded as a version of its
    work, so the owner can accept or reject it and reclaim the rejected ones (requirement 1)."""
    folder = getattr(profile, "folder", None)
    if folder is None:
        return []
    listing = Path(folder) / reclaim.OUTPUTS_FILE
    started = getattr(task, "start", None)
    try:
        if started is not None and listing.stat().st_mtime < started.timestamp():
            return []  # left over from an earlier run
    except OSError:
        return []
    paths = reclaim.outputs_from_folder(Path(folder))
    if not paths:
        return []
    card = getattr(profile, "card", None) or {}
    model = card.get("model") if isinstance(card.get("model"), str) else ""
    try:
        version = reclaim.add_version(config.state_dir, config.root, work_name(config, task, profile), paths, at=now,
                                      lane=getattr(profile, "lane", None) or "", model=model,
                                      task=str(getattr(task, "id", "")), note=f"{reclaim.OUTPUTS_FILE} of a governed task")
    except reclaim.ReclaimError as exc:
        return [f"{reclaim.OUTPUTS_FILE} not recorded as a version: {exc.problems[0]}"]
    return [f"recorded as {version.name} ({len(version.paths)} path{'s' if len(version.paths) != 1 else ''}); "
            f"the owner accepts or rejects it with `trefoil version accept|reject`"]


def _channel(config: Config, task: Any, profile: Any, outcome: Any, answer: str, now: datetime) -> list[str]:
    """The governor says on the channel what it saw end, next to whatever the lane said itself
    (requirement 2). Its posts are marked ``by: governor``."""
    lane = getattr(outcome, "lane", None) or getattr(profile, "lane", None)
    if not lane or not channel.load_settings(config).auto_post:
        return []
    failed = getattr(outcome, "decision", "") == "failed"
    failure = getattr(outcome, "failure_class", "") or ""
    label = getattr(task, "label", "") or ""
    text = (f"failed ({failure})" if failure else "failed") if failed else "finished"
    channel.post(config.state_dir, at=now, lane=lane, kind="status", state="blocked" if failed else "done",
                 task=str(getattr(task, "id", "")), text=f"{label}: {text}" if label else text, by=channel.GOVERNOR)
    return []
