"""Notes that describe the config, said once per config load (D48).

A note such as "two ``[governor.infer]`` rules give ``ram_mb``" or "group X parallel is 5,
lane Y cap is 3" is true of the config, not of one task or one tick. ``Said`` remembers
which notes one loaded config has already produced, and starts over when the config file
on disk changes. It reads the file and nothing else.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

MISSING = ""
UNREADABLE = "unreadable"


def fingerprint(path: Path | None) -> str:
    """A value that changes when the file's content changes: ``""`` for no file, and
    ``"unreadable"`` when it is there but cannot be read. A new modification time alone
    is not a change."""
    if path is None:
        return MISSING
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return MISSING
    except OSError:
        return UNREADABLE


def changed_note(name: str) -> str:
    return (f"{name} changed after it was loaded; the running governor keeps the config it loaded "
            f"(restart it to use the new file)")


class Said:
    """Which config notes were already said, per mode, since the config file last changed."""

    def __init__(self, path: Path | None, read: Callable[[Path | None], str] = fingerprint) -> None:
        self.path = path
        self._read = read
        self._loaded = read(path)  # the file as it was when this config was loaded
        self._current = self._loaded
        self._said: dict[str, list[str]] = {}

    @property
    def file_changed(self) -> bool:
        """Whether the file on disk is no longer the one this config was loaded from."""
        return self._current != self._loaded

    def refresh(self) -> bool:
        """Read the file again. When it changed since the last look, everything may be said
        again. Returns whether the file is no longer the one this config was loaded from."""
        current = self._read(self.path)
        if current != self._current:
            self._current = current
            self._said.clear()
        return self.file_changed

    def fresh(self, mode: str, notes: Iterable[str]) -> tuple[str, ...]:
        """The notes not said yet in this mode since the last change of the file."""
        said = self._said.setdefault(mode, [])
        new = [note for note in dict.fromkeys(notes) if note not in said]
        said.extend(new)
        return tuple(new)

    def said(self, mode: str) -> tuple[str, ...]:
        """Every note said in this mode since the last change of the file, oldest first."""
        return tuple(self._said.get(mode, ()))


def newest(rows: Iterable[Mapping[str, Any]], mode: str | None = None, event: str = "config_notes") -> tuple[str, ...]:
    """The notes of the newest ``config_notes`` row of a decision log (of ``mode``, when given):
    what the config last loaded had to say. No such row, or one that cannot be read: none."""
    found: tuple[str, ...] = ()
    for row in rows:
        if not isinstance(row, Mapping) or row.get("event") != event or (mode is not None and row.get("mode") != mode):
            continue
        notes = row.get("notes")
        found = tuple(str(note) for note in notes) if isinstance(notes, list) else ()
    return found
