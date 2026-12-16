"""Daily compaction of the vendor CLIs' own session histories (REQUIREMENTS v1.5, SESSIONS.md).

Claude Code, Codex and Antigravity each keep every session on the owner's disk, and the
folders only grow. Once a day ``trefoil sessions compact`` writes a compressed copy of every
session that has been quiet for ``keep_days`` into one archive, checks the copy byte for byte,
and records it in ``<archive>/index.jsonl``. What happens to the original is the owner's
setting:

- ``mode = "copy"`` (the default): the original is not touched. The archive is a compressed
  backup; Claude Code's own clean-up (``cleanupPeriodDays``, 30 days by default) or a lost
  Antigravity history no longer takes the session with it.
- ``mode = "move"``: once the copy is verified and the original still hashes the same, the
  original is removed and its space is freed. ``trefoil sessions restore`` puts the exact
  bytes back where they were. Antigravity's files are only moved when the owner also sets
  ``[sessions.antigravity] allow_move = true``: their format is not documented and the IDE's
  sidebar index lives elsewhere.
- ``mode = "plan"``: list only.

Fenced in the same way as ``reclaim`` (D52): only regular files under the configured vendor
folders and matching the vendor's patterns are read; links are not followed; a file written
in the last ``idle_minutes`` belongs to a running session and is skipped; nothing inside a
file is ever rewritten; the archive is never deleted by Trefoil. Nothing here starts, stops or
signals a process (REQUIREMENTS "hands off"), and nothing is sent anywhere.

Each session copied from Claude Code or Codex also gets one digest line (who, when, the first
request, the first commands; secrets redacted) in ``<archive>/digests/<vendor>.jsonl``, so
the research lane and the crystallizer can use old sessions without opening the archive."""

from __future__ import annotations

import gzip
import hashlib
import json
import lzma
import os
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any

from trefoil import ledger
from trefoil.config import Config, ConfigError, load_extension_table
from trefoil.timeutil import from_iso, to_iso

VENDORS = ("claude", "codex", "antigravity")
MODES = ("plan", "copy", "move")
FORMATS = {"gzip": ".gz", "xz": ".xz"}
INDEX_FILE = "index.jsonl"
DIGEST_DIR = "digests"
LAST_RUN_FILE = "last-run.json"
LOCK_FILE = ".compact.lock"
LOCK_STALE = timedelta(hours=6)
DUE_AFTER = timedelta(hours=20)  # --if-due: a run within the last 20 hours counts as today's
DEFAULT_PATHS = {
    "claude": ("~/.claude/projects",),
    "codex": ("~/.codex/sessions",),
    "antigravity": ("~/.gemini/antigravity/conversations", "~/.gemini/antigravity/brain"),
}
DEFAULT_PATTERNS = {
    "claude": ("*.jsonl",),
    "codex": ("rollout-*.jsonl",),
    "antigravity": ("*.pb", "*.md", "*.json"),
}
COPIED, MOVED, RESTORED, KEPT = "copied", "moved", "restored", "kept"
_TOP_KEYS = {"mode", "keep_days", "idle_minutes", "archive_dir", "format", "at", "digests", *VENDORS}
_VENDOR_KEYS = {"enabled", "paths", "patterns", "allow_move"}
_CLOCK = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_CHUNK = 1024 * 1024
DIGEST_TEXT = 160  # characters of the first request kept in a digest
DIGEST_COMMANDS = 8


class SessionsError(ValueError):
    def __init__(self, problems: Sequence[str] | str):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class VendorSettings:
    name: str
    enabled: bool = True
    paths: tuple[Path, ...] = ()
    patterns: tuple[str, ...] = ()
    allow_move: bool = True  # antigravity: False unless the owner sets it


@dataclass(frozen=True)
class SessionSettings:
    """``[sessions]`` in ``trefoil.toml``; see SESSIONS.md for every key."""

    mode: str = "copy"
    keep_days: int = 14
    idle_minutes: int = 120
    archive_dir: Path = Path("~/.trefoil/sessions").expanduser()
    format: str = "gzip"
    at: str = "04:30"  # local time for `trefoil sessions schedule`
    digests: bool = True
    vendors: tuple[VendorSettings, ...] = ()

    def vendor(self, name: str) -> VendorSettings:
        for item in self.vendors:
            if item.name == name:
                return item
        raise KeyError(name)


def settings_from_table(table: Mapping[str, Any], root: Path) -> SessionSettings:
    problems: list[str] = [f"[sessions] unknown key: {key}" for key in sorted(set(table) - _TOP_KEYS)]
    mode = table.get("mode", "copy")
    if mode not in MODES:
        problems.append(f"[sessions] mode must be one of: {', '.join(MODES)}")
    keep_days = _whole(table, "keep_days", 14, 0, 3650, problems)
    idle = _whole(table, "idle_minutes", 120, 10, 7 * 24 * 60, problems)
    fmt = table.get("format", "gzip")
    if fmt not in FORMATS:
        problems.append(f"[sessions] format must be one of: {', '.join(FORMATS)}")
    at = table.get("at", "04:30")
    if not isinstance(at, str) or not _CLOCK.match(at):
        problems.append("[sessions] at must be a time of day such as \"04:30\"")
    digests = table.get("digests", True)
    if not isinstance(digests, bool):
        problems.append("[sessions] digests must be true or false")
    archive = table.get("archive_dir", "~/.trefoil/sessions")
    if not isinstance(archive, str) or not archive.strip():
        problems.append("[sessions] archive_dir must be a folder")
        archive = "~/.trefoil/sessions"
    vendors = []
    for name in VENDORS:
        sub = table.get(name, {})
        if not isinstance(sub, Mapping):
            problems.append(f"[sessions.{name}] must be a table")
            sub = {}
        vendors.append(_vendor(name, sub, root, problems))
    if problems:
        raise ConfigError(problems)
    return SessionSettings(mode=mode, keep_days=keep_days, idle_minutes=idle, archive_dir=_path(root, archive), format=fmt,
                           at=at, digests=digests, vendors=tuple(vendors))


def _vendor(name: str, table: Mapping[str, Any], root: Path, problems: list[str]) -> VendorSettings:
    where = f"[sessions.{name}]"
    problems.extend(f"{where} unknown key: {key}" for key in sorted(set(table) - _VENDOR_KEYS))
    enabled = table.get("enabled", True)
    allow_move = table.get("allow_move", name != "antigravity")
    for key, value in (("enabled", enabled), ("allow_move", allow_move)):
        if not isinstance(value, bool):
            problems.append(f"{where} {key} must be true or false")
    lists = {}
    for key, default in (("paths", DEFAULT_PATHS[name]), ("patterns", DEFAULT_PATTERNS[name])):
        value = table.get(key, list(default))
        if not isinstance(value, list) or not value or not all(isinstance(item, str) and item.strip() for item in value):
            problems.append(f"{where} {key} must be a list of {'folders' if key == 'paths' else 'file name patterns'}")
            value = list(default)
        lists[key] = value
    for pattern in lists["patterns"]:
        if "/" in pattern or "\\" in pattern or pattern.strip("*?") == "":
            problems.append(f"{where} patterns are file names such as \"*.jsonl\", not paths or a bare *: {pattern!r}")
    return VendorSettings(name=name, enabled=enabled is True, paths=tuple(_path(root, item) for item in lists["paths"]),
                          patterns=tuple(lists["patterns"]), allow_move=allow_move is True)


def load_settings(config: Config) -> SessionSettings:
    return settings_from_table(load_extension_table(config.root, "sessions"), config.root)


def _whole(table: Mapping[str, Any], key: str, default: int, low: int, high: int, problems: list[str]) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        problems.append(f"[sessions] {key} must be a whole number from {low} to {high}")
        return default
    return value


def _path(root: Path, raw: str) -> Path:
    path = Path(os.path.expandvars(raw)).expanduser()
    return Path(os.path.abspath(path if path.is_absolute() else root / path))


# -- the archive's index -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    """The newest index row for one original file."""

    vendor: str
    source: str  # the original's absolute path
    archive: str  # the copy, relative to the archive folder
    sha256: str
    size: int
    packed: int
    mtime: float  # the original's modification time when it was copied
    action: str  # copied | moved | restored | kept
    at: str = ""

    @property
    def original_removed(self) -> bool:
        return self.action == MOVED


def load_index(settings: SessionSettings) -> dict[str, Entry]:
    rows, _bad = ledger.read(settings.archive_dir / INDEX_FILE, limit=1 << 40)
    found: dict[str, Entry] = {}
    for row in rows:
        try:
            entry = Entry(vendor=str(row["vendor"]), source=str(row["source"]), archive=str(row["archive"]),
                          sha256=str(row["sha256"]), size=int(row["size"]), packed=int(row["packed"]),
                          mtime=float(row["mtime"]), action=str(row["action"]), at=str(row.get("at", "")))
        except (KeyError, TypeError, ValueError):
            continue
        found[entry.source] = entry
    return found


def _record(settings: SessionSettings, entry: Entry) -> None:
    ledger.append(settings.archive_dir / INDEX_FILE, entry.__dict__)


# -- what a run would do -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    vendor: str
    path: Path
    size: int
    mtime: float
    state: str  # new | changed | archived | restored | clash | young | active
    archived: Entry | None = None

    @property
    def wanted(self) -> bool:
        return self.state in {"new", "changed", "archived"}


@dataclass
class Plan:
    mode: str
    items: list[Item] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # configured folders that do not exist

    def of(self, *states: str) -> list[Item]:
        return [item for item in self.items if item.state in states]

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "missing": self.missing,
                "items": [{"vendor": i.vendor, "path": str(i.path), "size": i.size, "state": i.state} for i in self.items]}


def plan(settings: SessionSettings, now: datetime, vendors: Sequence[str] = ()) -> Plan:
    """Every session file of the enabled vendors and what a run would do with it."""
    index = load_index(settings)
    result = Plan(mode=settings.mode)
    quiet_after = now - timedelta(days=settings.keep_days)
    idle_after = now - timedelta(minutes=settings.idle_minutes)
    for vendor in settings.vendors:
        if not vendor.enabled or (vendors and vendor.name not in vendors):
            continue
        for folder in vendor.paths:
            if not folder.is_dir() or folder.is_symlink():
                result.missing.append(f"{vendor.name}: {folder}")
                continue
            for path in _files(folder, vendor.patterns, settings.archive_dir):
                try:
                    info = path.lstat()
                except OSError:
                    continue
                moment = datetime.fromtimestamp(info.st_mtime, tz=now.tzinfo)
                known = index.get(str(path))
                if moment > idle_after:
                    state = "active"
                elif moment > quiet_after:
                    state = "young"
                elif known is None:
                    state = "new"
                elif known.action == MOVED:
                    state = "clash"  # a new file where a moved one was: its copy is not overwritten
                elif known.action == RESTORED and known.size == info.st_size:
                    state = "restored"  # put back on purpose: left as it is until it changes
                elif known.size == info.st_size and known.mtime == info.st_mtime:
                    state = "archived"
                else:
                    state = "changed"
                result.items.append(Item(vendor.name, path, info.st_size, info.st_mtime, state, known))
    result.items.sort(key=lambda item: (item.vendor, str(item.path)))
    return result


def _files(folder: Path, patterns: Sequence[str], archive: Path) -> Iterator[Path]:
    archive_text = os.path.abspath(archive)
    for top, dirs, names in os.walk(folder, followlinks=False):
        if os.path.abspath(top).startswith(archive_text):
            dirs[:] = []
            continue
        dirs[:] = [name for name in dirs if not os.path.islink(os.path.join(top, name))]
        for name in names:
            path = Path(top) / name
            if any(path.match(pattern) for pattern in patterns) and path.is_file() and not path.is_symlink():
                yield path


# -- a run -------------------------------------------------------------------------------------------------


@dataclass
class Outcome:
    copied: list[Item] = field(default_factory=list)
    moved: list[Item] = field(default_factory=list)
    skipped: list[tuple[Item, str]] = field(default_factory=list)
    original_bytes: int = 0
    packed_bytes: int = 0
    freed: int = 0
    digests: int = 0


def compact(settings: SessionSettings, found: Plan, now: datetime) -> Outcome:
    """Copy, verify and (in move mode) remove originals, as the plan lists them."""
    outcome = Outcome()
    if settings.mode == "plan":
        return outcome
    settings.archive_dir.mkdir(parents=True, exist_ok=True)
    with _Lock(settings, now):
        index = load_index(settings)
        for item in found.items:
            if not item.wanted:
                continue
            known = index.get(str(item.path))
            try:
                if item.state == "archived" and known is not None:
                    entry = known
                else:
                    entry = _copy(settings, item, now)
                    outcome.copied.append(item)
                    outcome.original_bytes += entry.size
                    outcome.packed_bytes += entry.packed
                    if settings.digests and _write_digest(settings, item, now):
                        outcome.digests += 1
                if may_move(settings, item.vendor):
                    _move(settings, item, entry, now)
                    outcome.moved.append(item)
                    outcome.freed += entry.size
            except _Skip as why:
                outcome.skipped.append((item, str(why)))
            except OSError as exc:
                outcome.skipped.append((item, f"cannot read or write: {exc.strerror or exc}"))
        _write_json(settings.archive_dir / LAST_RUN_FILE, {"at": to_iso(now), "mode": settings.mode})
    return outcome


def may_move(settings: SessionSettings, vendor: str) -> bool:
    return settings.mode == "move" and settings.vendor(vendor).allow_move


class _Skip(Exception):
    pass


def archive_name(settings: SessionSettings, vendor: str, path: Path) -> str:
    """Where a file's copy goes: ``<vendor>/<folder>-<hash of the folder>/<path inside it><suffix>``."""
    for folder in settings.vendor(vendor).paths:
        try:
            inner = path.relative_to(folder)
        except ValueError:
            continue
        tag = hashlib.sha256(str(folder).encode("utf-8")).hexdigest()[:8]
        return "/".join((vendor, f"{folder.name or 'root'}-{tag}", *inner.parts)) + FORMATS[settings.format]
    raise _Skip("not inside a configured folder")


def _copy(settings: SessionSettings, item: Item, now: datetime) -> Entry:
    relative = archive_name(settings, item.vendor, item.path)
    target = settings.archive_dir / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.stem + ".part" + target.suffix)  # keeps .gz / .xz: it is read back as one
    before = item.path.lstat()
    digest = hashlib.sha256()
    try:
        with item.path.open("rb") as source, _writer(temporary, settings.format) as packed:
            for chunk in iter(lambda: source.read(_CHUNK), b""):
                digest.update(chunk)
                packed.write(chunk)
        after = item.path.lstat()
        if (after.st_size, after.st_mtime) != (before.st_size, before.st_mtime):
            raise _Skip("it changed while it was read; next run")
        if _hash_packed(temporary) != digest.hexdigest():
            raise _Skip("the compressed copy did not read back the same; nothing changed")
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    entry = Entry(vendor=item.vendor, source=str(item.path), archive=relative, sha256=digest.hexdigest(),
                  size=before.st_size, packed=target.stat().st_size, mtime=before.st_mtime, action=COPIED, at=to_iso(now))
    _record(settings, entry)
    return entry


def _move(settings: SessionSettings, item: Item, entry: Entry, now: datetime) -> None:
    """Remove the original only when it is still the file that was copied, and the copy reads back as it."""
    info = item.path.lstat()
    if (info.st_size, info.st_mtime) != (entry.size, entry.mtime) or _hash_file(item.path) != entry.sha256:
        _record(settings, replace(entry, action=KEPT, at=to_iso(now)))
        raise _Skip("it changed after it was copied; the original is kept and copied again next run")
    if _hash_packed(settings.archive_dir / entry.archive) != entry.sha256:
        raise _Skip("the copy in the archive does not read back as the original; the original is kept")
    item.path.unlink()
    _record(settings, replace(entry, action=MOVED, at=to_iso(now)))


# -- restore -------------------------------------------------------------------------------------------------


@dataclass
class Restored:
    restored: list[Entry] = field(default_factory=list)
    skipped: list[tuple[Entry, str]] = field(default_factory=list)


def restore(settings: SessionSettings, now: datetime, *, sources: Sequence[str] = (), vendors: Sequence[str] = (),
            keep_time: bool = False) -> Restored:
    """Put moved originals back, byte for byte. A file already at the original place is never
    overwritten. The restored file gets the current time unless ``keep_time``: Claude Code
    deletes sessions older than its ``cleanupPeriodDays`` at start-up, by their age."""
    result = Restored()
    wanted = {os.path.abspath(Path(item).expanduser()) for item in sources}
    for entry in load_index(settings).values():
        if not entry.original_removed or (vendors and entry.vendor not in vendors) or (wanted and entry.source not in wanted):
            continue
        source = Path(entry.source)
        if source.exists() or source.is_symlink():
            if source.is_file() and _hash_file(source) == entry.sha256:
                _record(settings, replace(entry, action=RESTORED, at=to_iso(now)))
                result.restored.append(entry)
            else:
                result.skipped.append((entry, "a different file is at the original place now; it was left alone"))
            continue
        temporary = source.with_name(source.name + ".trefoil-restore")
        try:
            source.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            with _reader(settings.archive_dir / entry.archive) as packed, temporary.open("xb") as out:
                for chunk in iter(lambda: packed.read(_CHUNK), b""):
                    digest.update(chunk)
                    out.write(chunk)
            if digest.hexdigest() != entry.sha256:
                result.skipped.append((entry, "the copy in the archive does not match its record; nothing was restored"))
                continue
            if keep_time:
                os.utime(temporary, (entry.mtime, entry.mtime))
            if source.exists():
                result.skipped.append((entry, "a file appeared at the original place meanwhile; it was left alone"))
                continue
            os.replace(temporary, source)
            _record(settings, replace(entry, action=RESTORED, at=to_iso(now)))
            result.restored.append(entry)
        except (OSError, EOFError, lzma.LZMAError) as exc:
            result.skipped.append((entry, f"cannot restore: {getattr(exc, 'strerror', None) or exc}"))
        finally:
            if temporary.exists():
                temporary.unlink()
    return result


# -- once a day ------------------------------------------------------------------------------------------------


def last_run(settings: SessionSettings) -> datetime | None:
    try:
        return from_iso(json.loads((settings.archive_dir / LAST_RUN_FILE).read_text(encoding="utf-8"))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def is_due(settings: SessionSettings, now: datetime) -> bool:
    before = last_run(settings)
    return before is None or now - before >= DUE_AFTER


def schedule_text(settings: SessionSettings, project: Path, system: str = "") -> str:
    """The lines that run ``compact --if-due`` once a day, for the owner to install. Trefoil installs nothing."""
    system = system or {"win32": "windows", "darwin": "mac"}.get(sys.platform, "linux")
    hour, minute = (int(part) for part in settings.at.split(":"))
    command = f'trefoil --project "{project}" sessions compact --if-due'
    if system == "windows":
        return (f'schtasks /Create /SC DAILY /ST {hour:02d}:{minute:02d} /TN "Trefoil sessions" '
                f'/TR "{command.replace(chr(34), chr(92) + chr(34))}"\n'
                "Run it once in a terminal; `schtasks /Delete /TN \"Trefoil sessions\"` removes it.")
    if system == "mac":
        return "\n".join((
            "Save as ~/Library/LaunchAgents/dev.trefoil.sessions.plist, then: launchctl load ~/Library/LaunchAgents/dev.trefoil.sessions.plist",
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<plist version="1.0"><dict>',
            "  <key>Label</key><string>dev.trefoil.sessions</string>",
            "  <key>ProgramArguments</key><array><string>/bin/sh</string><string>-lc</string>"
            f"<string>{_xml(command)}</string></array>",
            f"  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>{hour}</integer>"
            f"<key>Minute</key><integer>{minute}</integer></dict>",
            "</dict></plist>"))
    if system == "systemd":
        return "\n".join((
            "# ~/.config/systemd/user/trefoil-sessions.service", "[Unit]", "Description=Trefoil: compact session histories", "",
            "[Service]", "Type=oneshot", f"ExecStart=/bin/sh -lc '{command}'", "",
            "# ~/.config/systemd/user/trefoil-sessions.timer", "[Unit]", "Description=Trefoil sessions, daily", "",
            "[Timer]", f"OnCalendar=*-*-* {hour:02d}:{minute:02d}:00", "Persistent=true", "",
            "[Install]", "WantedBy=timers.target", "",
            "# then: systemctl --user daemon-reload && systemctl --user enable --now trefoil-sessions.timer"))
    return (f"{minute} {hour} * * * {command} >> \"{settings.archive_dir / 'cron.log'}\" 2>&1\n"
            "Add it with `crontab -e`. `--if-due` makes a second run on the same day do nothing.")


def _xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# -- digests -----------------------------------------------------------------------------------------------------


def _write_digest(settings: SessionSettings, item: Item, now: datetime) -> bool:
    """One line about a Claude Code or Codex session, from the original just copied. Secrets are
    redacted before anything is parsed, as in the crystallizer. Antigravity's files get none: their
    format is not documented."""
    if item.vendor not in {"claude", "codex"}:
        return False
    from trefoil.crystallizer.redact import redact
    from trefoil.crystallizer.transcripts import read_session

    try:
        session = read_session(item.path)
        records = []
        with item.path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    record = json.loads(redact(line)[0])
                except ValueError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except OSError:
        return False
    row = {
        "at": to_iso(now), "vendor": item.vendor, "source": str(item.path),
        "archive": archive_name(settings, item.vendor, item.path), "bytes": item.size,
        "session": session.session_id if session else "", "model": session.model if session else "",
        "started": to_iso(session.started) if session and session.started else "",
        "first_request": ledger.text(_first_request(records), DIGEST_TEXT),
        "commands": len(session.actions) if session else 0,
        "first_commands": [ledger.text(action.command, 200) for action in (session.actions if session else ())][:DIGEST_COMMANDS],
    }
    ledger.append(settings.archive_dir / DIGEST_DIR / f"{item.vendor}.jsonl", row)
    return True


def _first_request(records: Sequence[Mapping[str, Any]]) -> str:
    for record in records:
        message = record.get("message")
        if record.get("type") == "user" and isinstance(message, dict):  # Claude Code
            text = _text_of(message.get("content"))
            if text and not text.startswith("<"):
                return text
        payload = record.get("payload")
        if isinstance(payload, dict):  # Codex
            if payload.get("type") == "user_message" and isinstance(payload.get("message"), str):
                return payload["message"]
            if payload.get("type") == "message" and payload.get("role") == "user":
                text = _text_of(payload.get("content"))
                if text and not text.startswith("<"):
                    return text
    return ""


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [block.get("text", "") for block in content
                 if isinstance(block, dict) and block.get("type") in {"text", "input_text"} and isinstance(block.get("text"), str)]
        return " ".join(part.strip() for part in parts if part.strip())
    return ""


# -- files ---------------------------------------------------------------------------------------------------------


def open_any(path: Path) -> IO[bytes]:
    """A plain, ``.gz`` or ``.xz`` file, opened for reading bytes."""
    return _reader(Path(path))


def _reader(path: Path) -> IO[bytes]:
    if path.suffix == ".gz":
        return gzip.open(path, "rb")
    if path.suffix == ".xz":
        return lzma.open(path, "rb")
    return path.open("rb")


class _GzipWriter(gzip.GzipFile):
    """A gzip file without a name or time in its header, that also closes the file under it."""

    def __init__(self, path: Path):
        self._raw = path.open("xb")
        super().__init__(filename="", mode="wb", fileobj=self._raw, compresslevel=9, mtime=0)

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._raw.close()


def _writer(path: Path, fmt: str) -> IO[bytes]:
    if fmt == "xz":
        return lzma.open(path, "xb", preset=6)
    return _GzipWriter(path)


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hash_packed(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with _reader(path) as handle:
            for chunk in iter(lambda: handle.read(_CHUNK), b""):
                digest.update(chunk)
    except (OSError, EOFError, lzma.LZMAError):
        return ""
    return digest.hexdigest()


def _write_json(path: Path, data: Mapping[str, Any]) -> None:
    temporary = path.with_name(path.name + ".part")
    temporary.write_text(json.dumps(dict(data), indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


class _Lock:
    """One run at a time per archive. A lock older than six hours is taken as left behind by a run that died."""

    def __init__(self, settings: SessionSettings, now: datetime):
        self.path = settings.archive_dir / LOCK_FILE
        self.now = now

    def __enter__(self) -> _Lock:
        for _attempt in range(2):
            try:
                handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    started = from_iso(self.path.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    started = datetime.fromtimestamp(self.path.stat().st_mtime, tz=self.now.tzinfo)
                if self.now - started < LOCK_STALE:
                    raise SessionsError(f"another `trefoil sessions compact` is running (lock {self.path})") from None
                self.path.unlink(missing_ok=True)
                continue
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(to_iso(self.now))
            return self
        raise SessionsError(f"cannot take the lock {self.path}")

    def __exit__(self, *exc: object) -> None:
        self.path.unlink(missing_ok=True)


def describe_size(size: int) -> str:
    from trefoil.reclaim import describe_size as describe

    return describe(size)
