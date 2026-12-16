"""Append-only JSON-lines ledgers in the state directory.

The v1.2 records (versions, the channel, score evidence, feedback, entropy measurements)
are all kept this way: one JSON object per line, never rewritten, so two processes can add
to a ledger at once and a reader can always tell what was recorded when. A line that is not
a JSON object is counted and skipped; it never stops a reader."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

READ_LIMIT = 8 * 1024 * 1024  # bytes read from the end of a large ledger


def append(path: Path, row: Mapping[str, Any]) -> None:
    """Add one row. The line is written with one call, so rows from two writers do not mix."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(line)


def read(path: Path, limit: int = READ_LIMIT) -> tuple[list[dict[str, Any]], int]:
    """``(rows, unreadable lines)``, oldest first; the newest part only when the file is large.
    A missing file is an empty ledger."""
    path = Path(path)
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            if size > limit:
                stream.seek(size - limit)
                stream.readline()  # drop the partial first line
            raw = stream.read()
    except OSError:
        return [], 0
    rows: list[dict[str, Any]] = []
    bad = 0
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(item, dict):
            rows.append(item)
        else:
            bad += 1
    return rows, bad


def text(value: Any, limit: int = 0) -> str:
    """A value as one line of text: control characters become spaces, runs of whitespace one space."""
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in str(value or "")).split())
    return cleaned[:limit] if limit and len(cleaned) > limit else cleaned
