"""Release storage (v1.2 requirement 1): versions of a piece of work, the owner's verdicts on
them, and deleting what a rejected version left behind once another version is accepted.

A *work* is anything tried more than once (a card, a task folder, an asset). Each try is a
*version*: a number and the paths it produced, kept in ``.trefoil/versions.jsonl``. The
owner accepts or rejects a version. A rejected version becomes *reclaimable* when another
version of the same work is accepted: the owner has what he wants, so the rejected files
only take disk space.

Deleting is the one thing here that cannot be undone, so it is fenced in:

- only paths recorded for the reclaimable version are touched, never a pattern or a guess;
- a path must lie inside ``[reclaim] roots`` (the project root by default) and may not be a
  root, the project root, the state directory, ``trefoil.toml``, a ``.git`` directory or a
  folder that holds one, nor match ``[reclaim] protect``;
- a path that a kept version also uses (the same path, a folder around it or a file inside
  it) is left alone;
- links are not followed and not removed;
- ``plan`` only lists; ``apply`` deletes or moves to the trash, and writes what it did to
  the ledger.

Nothing here stops, pauses or signals a process (REQUIREMENTS "hands off")."""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trefoil import ledger
from trefoil.config import CONFIG_FILE, Config, ConfigError, load_extension_table
from trefoil.timeutil import from_iso, to_iso

VERSIONS_FILE = "versions.jsonl"
OUTPUTS_FILE = "OUTPUTS.txt"  # in a task folder: the paths a run produced, one per line
ON_ACCEPT = ("plan", "delete", "trash", "off")
CONFIRM = ("terminal", "none")
VERDICTS = ("accepted", "rejected")
DELETE, TRASH = "delete", "trash"
DEFAULT_TRASH_DAYS = 7
_KEYS = {"on_accept", "confirm", "roots", "protect", "trash_dir", "trash_days"}
_SLUG = re.compile(r"[^A-Za-z0-9._-]+")


class ReclaimError(ValueError):
    """A version or verdict that cannot be recorded; ``problems`` says why."""

    def __init__(self, problems: Sequence[str] | str):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class ReclaimSettings:
    """``[reclaim]`` in ``trefoil.toml``.

    ``on_accept``: what ``trefoil version accept`` does with the versions it makes
    reclaimable. ``plan`` (the default) lists them and deletes nothing; ``delete`` and
    ``trash`` go on to remove them, after the confirmation ``confirm`` asks for; ``off`` says
    nothing. ``confirm = "terminal"`` (the default): files are removed only after the owner
    types a one-time code at an interactive terminal. ``"none"`` is the owner's opt-in to
    removal from a script."""

    on_accept: str = "plan"
    confirm: str = "terminal"
    roots: tuple[Path, ...] = ()
    protect: tuple[str, ...] = ()
    trash_dir: Path = Path(".trefoil/trash")
    trash_days: int = DEFAULT_TRASH_DAYS


def settings_from_table(table: Mapping[str, Any], root: Path, state_dir: Path) -> ReclaimSettings:
    problems: list[str] = []
    for key in sorted(set(table) - _KEYS):
        problems.append(f"[reclaim] unknown key: {key}")
    on_accept = table.get("on_accept", "plan")
    if on_accept not in ON_ACCEPT:
        problems.append(f"[reclaim] on_accept must be one of: {', '.join(ON_ACCEPT)}")
    confirm = table.get("confirm", "terminal")
    if confirm not in CONFIRM:
        problems.append(f"[reclaim] confirm must be one of: {', '.join(CONFIRM)}")
    roots = table.get("roots", ["."])
    if not isinstance(roots, list) or not roots or not all(isinstance(item, str) and item.strip() for item in roots):
        problems.append("[reclaim] roots must be a list of folders (default: the project root)")
        roots = ["."]
    protect = table.get("protect", [])
    if not isinstance(protect, list) or not all(isinstance(item, str) and item.strip() for item in protect):
        problems.append("[reclaim] protect must be a list of glob patterns")
        protect = []
    trash_dir = table.get("trash_dir", "")
    if not isinstance(trash_dir, str):
        problems.append("[reclaim] trash_dir must be a path")
        trash_dir = ""
    trash_days = table.get("trash_days", DEFAULT_TRASH_DAYS)
    if isinstance(trash_days, bool) or not isinstance(trash_days, int) or not 0 <= trash_days <= 3650:
        problems.append("[reclaim] trash_days must be a whole number from 0 to 3650")
        trash_days = DEFAULT_TRASH_DAYS
    if problems:
        raise ConfigError(problems)
    return ReclaimSettings(
        on_accept=on_accept,
        confirm=confirm,
        roots=tuple(_real(root / item) for item in roots),
        protect=tuple(protect),
        trash_dir=_real(root / trash_dir) if trash_dir else _real(state_dir / "trash"),
        trash_days=trash_days,
    )


def load_settings(config: Config) -> ReclaimSettings:
    return settings_from_table(load_extension_table(config.root, "reclaim"), config.root, config.state_dir)


# -- the versions ledger -------------------------------------------------------------------------


@dataclass(frozen=True)
class Version:
    work: str
    number: int
    paths: tuple[str, ...]  # relative to the project root (posix) when inside it, else absolute
    at: str = ""
    lane: str = ""
    model: str = ""
    task: str = ""
    note: str = ""
    verdict: str = ""  # accepted | rejected | "" (no verdict yet)
    verdict_at: str = ""
    verdict_by: str = ""
    why: str = ""
    reclaimed_at: str = ""  # when its files were last removed

    @property
    def name(self) -> str:
        return f"{self.work} v{self.number}"

    def to_dict(self) -> dict[str, Any]:
        return {"work": self.work, "version": self.number, "paths": list(self.paths), "at": self.at, "lane": self.lane,
                "model": self.model, "task": self.task, "note": self.note, "verdict": self.verdict,
                "verdict_at": self.verdict_at, "verdict_by": self.verdict_by, "why": self.why,
                "reclaimed_at": self.reclaimed_at}


@dataclass(frozen=True)
class Book:
    """Every recorded version, by work, in version order."""

    works: Mapping[str, tuple[Version, ...]] = field(default_factory=dict)
    unreadable: int = 0

    def versions(self, work: str | None = None) -> tuple[Version, ...]:
        if work is not None:
            return tuple(self.works.get(work, ()))
        return tuple(item for name in sorted(self.works) for item in self.works[name])

    def get(self, work: str, number: int | None = None) -> Version:
        found = self.works.get(work)
        if not found:
            raise ReclaimError(f"no version of {work!r} is recorded (trefoil version list)")
        if number is None:
            return found[-1]
        for item in found:
            if item.number == number:
                return item
        raise ReclaimError(f"{work!r} has no version {number} (it has {', '.join(str(v.number) for v in found)})")

    def reclaimable(self, work: str | None = None) -> tuple[Version, ...]:
        """Rejected versions of a work that has an accepted version."""
        out = []
        for name in ([work] if work is not None else sorted(self.works)):
            versions = self.works.get(name, ())
            if any(item.verdict == "accepted" for item in versions):
                out.extend(item for item in versions if item.verdict == "rejected")
        return tuple(out)


def load(state_dir: Path) -> Book:
    rows, bad = ledger.read(Path(state_dir) / VERSIONS_FILE)
    works: dict[str, dict[int, Version]] = {}
    for row in rows:
        work, number = row.get("work"), row.get("version")
        if not isinstance(work, str) or not work or isinstance(number, bool) or not isinstance(number, int):
            bad += 1
            continue
        event = row.get("event")
        known = works.setdefault(work, {})
        if event == "version":
            paths = row.get("paths")
            if not isinstance(paths, list) or not all(isinstance(item, str) and item for item in paths):
                bad += 1
                continue
            known[number] = Version(work, number, tuple(paths), at=_s(row, "at"), lane=_s(row, "lane"),
                                    model=_s(row, "model"), task=_s(row, "task"), note=_s(row, "note"))
        elif event == "verdict" and number in known and row.get("verdict") in VERDICTS:
            known[number] = replace(known[number], verdict=row["verdict"], verdict_at=_s(row, "at"),
                                    verdict_by=_s(row, "by"), why=_s(row, "why"))
        elif event == "reclaimed" and number in known:
            known[number] = replace(known[number], reclaimed_at=_s(row, "at"))
        else:
            bad += 1
    return Book({name: tuple(found[n] for n in sorted(found)) for name, found in works.items() if found}, bad)


def add_version(state_dir: Path, root: Path, work: str, paths: Sequence[str | os.PathLike[str]], *, at: datetime,
                lane: str = "", model: str = "", task: str = "", note: str = "") -> Version:
    """Record the next version of ``work`` and the paths it produced. Every path must exist:
    a version is a record of what is on disk, not of what was planned."""
    work = ledger.text(work, 200)
    if not work:
        raise ReclaimError("give the work a name (a card id, a task folder, an asset name)")
    stored, problems = [], []
    for raw in paths:
        path = Path(raw) if os.path.isabs(os.fspath(raw)) else Path(root) / raw
        if not os.path.lexists(path):
            problems.append(f"no such path: {raw}")
            continue
        text = _stored(path, Path(root))
        if text not in stored:
            stored.append(text)
    if problems:
        raise ReclaimError(problems)
    if not stored:
        raise ReclaimError("a version needs at least one path it produced")
    book = load(state_dir)
    existing = book.works.get(work, ())
    for item in existing:
        if item.paths == tuple(stored) and not item.verdict and item.task == ledger.text(task, 120):
            return item  # the same try recorded twice (a governor restart, a repeated command)
    number = existing[-1].number + 1 if existing else 1
    version = Version(work, number, tuple(stored), at=to_iso(at), lane=ledger.text(lane, 80),
                      model=ledger.text(model, 120), task=ledger.text(task, 120), note=ledger.text(note, 300))
    ledger.append(Path(state_dir) / VERSIONS_FILE, {
        "event": "version", "work": work, "version": number, "paths": list(version.paths), "at": version.at,
        "lane": version.lane, "model": version.model, "task": version.task, "note": version.note})
    return version


def set_verdict(state_dir: Path, work: str, number: int | None, verdict: str, *, at: datetime, why: str = "",
                by: str = "owner") -> Version:
    """The owner's verdict on one version (the latest when ``number`` is ``None``). A later
    verdict on the same version replaces the earlier one."""
    if verdict not in VERDICTS:
        raise ReclaimError(f"a verdict is one of: {', '.join(VERDICTS)}")
    version = load(state_dir).get(work, number)
    ledger.append(Path(state_dir) / VERSIONS_FILE, {
        "event": "verdict", "work": version.work, "version": version.number, "verdict": verdict, "at": to_iso(at),
        "by": ledger.text(by, 80) or "owner", "why": ledger.text(why, 300)})
    return replace(version, verdict=verdict, verdict_at=to_iso(at), verdict_by=by, why=ledger.text(why, 300))


def outputs_from_folder(folder: Path) -> tuple[str, ...]:
    """The paths a run says it produced: ``OUTPUTS.txt`` in the task folder, one path per
    line (relative to the folder, or absolute); blank lines and ``#`` comments are skipped."""
    try:
        text = (Path(folder) / OUTPUTS_FILE).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ()
    found = []
    for line in text.splitlines()[:500]:
        line = line.strip()
        if line and not line.startswith("#"):
            found.append(line if os.path.isabs(line) else os.fspath(Path(folder) / line))
    return tuple(found)


# -- the plan ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    """One path of a reclaimable version, and what would happen to it."""

    work: str
    number: int
    path: Path
    size: int = 0  # bytes it holds
    files: int = 0
    action: str = "remove"  # remove | skip
    reason: str = ""  # why it is skipped

    def to_dict(self) -> dict[str, Any]:
        return {"work": self.work, "version": self.number, "path": os.fspath(self.path), "bytes": self.size,
                "files": self.files, "action": self.action, "reason": self.reason}


@dataclass(frozen=True)
class Plan:
    items: tuple[Item, ...] = ()

    @property
    def removable(self) -> tuple[Item, ...]:
        return tuple(item for item in self.items if item.action == "remove")

    @property
    def skipped(self) -> tuple[Item, ...]:
        return tuple(item for item in self.items if item.action == "skip")

    @property
    def size(self) -> int:
        return sum(item.size for item in self.removable)

    def to_dict(self) -> dict[str, Any]:
        return {"bytes": self.size, "items": [item.to_dict() for item in self.items]}


def plan(book: Book, settings: ReclaimSettings, config: Config, *, work: str | None = None) -> Plan:
    """What reclaiming would remove now, and what it would leave and why. Reads only."""
    root = _real(config.root)
    state_dir = _real(config.state_dir)
    targets = book.reclaimable(work)
    target_keys = {(item.work, item.number) for item in book.reclaimable()}
    kept = [(other, _absolute(text, root)) for other in book.versions()
            if (other.work, other.number) not in target_keys for text in other.paths]
    items: list[Item] = []
    seen: set[Path] = set()
    for version in targets:
        for text in version.paths:
            path = _absolute(text, root)
            if path in seen or not os.path.lexists(path):
                continue  # recorded twice, or already gone
            seen.add(path)
            reason = _refusal(path, root, state_dir, settings, kept)
            if reason:
                items.append(Item(version.work, version.number, path, action="skip", reason=reason))
                continue
            size, files = measure(path)
            items.append(Item(version.work, version.number, path, size, files))
    return Plan(tuple(items))


def _refusal(path: Path, root: Path, state_dir: Path, settings: ReclaimSettings,
             kept: Sequence[tuple[Version, Path]]) -> str:
    """Why ``path`` must not be removed, or ``""``."""
    if path.is_symlink():
        return "a link: links are not followed and not removed"
    real = _real(path)
    if real != path:
        return f"reached through a link (it is really {real}): not removed"
    if _within(root, real) or any(_within(base, real) for base in settings.roots):
        return "it holds the project root or a [reclaim] root"
    if not any(_within(real, base) and real != base for base in settings.roots):
        return "outside [reclaim] roots"
    if _within(real, state_dir) or _within(state_dir, real):
        return "Trefoil's own state directory"
    if real == root / CONFIG_FILE:
        return "the project's configuration file"
    if ".git" in real.parts or (real.is_dir() and os.path.lexists(real / ".git")):
        return "a git repository or a part of one (.git)"
    shown = _stored(real, root)
    for pattern in settings.protect:
        if fnmatch.fnmatch(shown, pattern) or fnmatch.fnmatch(real.name, pattern):
            return f"protected by [reclaim] protect ({pattern})"
    for other, other_path in kept:
        if _within(real, other_path) or _within(other_path, real):
            state = other.verdict or "no verdict yet"
            return f"shared with {other.name} ({state}), which is kept"
    return ""


def measure(path: Path) -> tuple[int, int]:
    """``(bytes, files)`` under ``path``, links not followed."""
    try:
        if not path.is_dir() or path.is_symlink():
            return path.lstat().st_size, 1
    except OSError:
        return 0, 0
    size = files = 0
    stack = [path]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            size += entry.stat(follow_symlinks=False).st_size
                            files += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return size, files


# -- removing ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Removal:
    item: Item
    done: str  # deleted | trashed | failed
    detail: str = ""  # where it went, or why it failed

    def to_dict(self) -> dict[str, Any]:
        return {**self.item.to_dict(), "done": self.done, "detail": self.detail}


@dataclass(frozen=True)
class Result:
    removals: tuple[Removal, ...] = ()

    @property
    def freed(self) -> int:
        """Bytes no longer on disk. Trashed files still take space until the trash is purged."""
        return sum(entry.item.size for entry in self.removals if entry.done == "deleted")

    @property
    def trashed(self) -> int:
        return sum(entry.item.size for entry in self.removals if entry.done == "trashed")

    @property
    def failures(self) -> tuple[Removal, ...]:
        return tuple(entry for entry in self.removals if entry.done == "failed")


def apply(found: Plan, settings: ReclaimSettings, config: Config, *, at: datetime, action: str = DELETE) -> Result:
    """Remove the plan's removable paths: ``delete`` for good, or ``trash`` (moved under
    ``[reclaim] trash_dir``, where ``purge_trash`` deletes them after ``trash_days``). Each
    path is checked once more right before it goes, and what happened is written to the
    versions ledger. One failure does not stop the rest."""
    if action not in (DELETE, TRASH):
        raise ReclaimError(f"reclaim action must be {DELETE} or {TRASH}")
    root, state_dir = _real(config.root), _real(config.state_dir)
    book = load(config.state_dir)
    target_keys = {(item.work, item.number) for item in book.reclaimable()}
    kept = [(other, _absolute(text, root)) for other in book.versions()
            if (other.work, other.number) not in target_keys for text in other.paths]
    removals: list[Removal] = []
    for item in found.removable:
        if (item.work, item.number) not in target_keys:
            removals.append(Removal(item, "failed", "its version is no longer reclaimable (the verdicts changed)"))
            continue
        if not os.path.lexists(item.path):
            continue
        reason = _refusal(item.path, root, state_dir, settings, kept)
        if reason:
            removals.append(Removal(item, "failed", reason))
            continue
        try:
            if action == TRASH:
                target = _trash_target(settings.trash_dir, at, item, root)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(os.fspath(item.path), os.fspath(target))
                removals.append(Removal(item, "trashed", os.fspath(target)))
            elif item.path.is_dir():
                shutil.rmtree(item.path)
                removals.append(Removal(item, "deleted"))
            else:
                item.path.unlink()
                removals.append(Removal(item, "deleted"))
        except OSError as exc:
            removals.append(Removal(item, "failed", f"{type(exc).__name__}: {exc}"))
    by_version: dict[tuple[str, int], list[Removal]] = {}
    for entry in removals:
        by_version.setdefault((entry.item.work, entry.item.number), []).append(entry)
    for (work, number), entries in by_version.items():
        ledger.append(Path(config.state_dir) / VERSIONS_FILE, {
            "event": "reclaimed", "work": work, "version": number, "at": to_iso(at), "action": action,
            "bytes": sum(entry.item.size for entry in entries if entry.done != "failed"),
            "paths": [{"path": _stored(entry.item.path, root), "bytes": entry.item.size, "done": entry.done,
                       "detail": entry.detail} for entry in entries]})
    return Result(tuple(removals))


def purge_trash(settings: ReclaimSettings, now: datetime, *, everything: bool = False) -> tuple[int, int]:
    """Delete trash batches older than ``trash_days`` (all of them with ``everything``).
    ``(bytes freed, batches removed)``. Only folders this module named are touched."""
    freed = removed = 0
    try:
        batches = sorted(entry for entry in settings.trash_dir.iterdir() if entry.is_dir() and not entry.is_symlink())
    except OSError:
        return 0, 0
    for batch in batches:
        try:
            made = from_iso(batch.name.replace("_", ":"))
        except ValueError:
            continue  # not a batch this module made
        if not everything and now - made < timedelta(days=settings.trash_days):
            continue
        size, _ = measure(batch)
        try:
            shutil.rmtree(batch)
        except OSError:
            continue
        freed += size
        removed += 1
    return freed, removed


def _trash_target(trash_dir: Path, at: datetime, item: Item, root: Path) -> Path:
    batch = trash_dir / to_iso(at).replace(":", "_")
    slug = _SLUG.sub("-", item.work).strip("-")[:60] or "work"
    shown = _stored(item.path, root)
    anchor = Path(shown).anchor
    tail = Path(*[part for part in Path(shown).parts if part not in (anchor, "..")])
    return batch / f"{slug}-v{item.number}" / tail


def describe_size(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _real(path: Path) -> Path:
    return Path(os.path.realpath(os.fspath(path)))


def _absolute(text: str, root: Path) -> Path:
    path = Path(text)
    return Path(os.path.normpath(path if path.is_absolute() else root / path))


def _within(path: Path, base: Path) -> bool:
    """Whether ``path`` is ``base`` or lies under it."""
    return path == base or base in path.parents


def _stored(path: Path, root: Path) -> str:
    absolute = Path(os.path.normpath(os.path.abspath(os.fspath(path))))
    for base in (Path(os.path.normpath(os.path.abspath(os.fspath(root)))), _real(root)):
        try:
            return absolute.relative_to(base).as_posix()
        except ValueError:
            continue
    return os.fspath(absolute)


def _s(row: Mapping[str, Any], key: str) -> str:
    value = row.get(key)
    return value if isinstance(value, str) else ""
