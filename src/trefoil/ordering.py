"""Release order and ``after`` dependencies for governor mode.

Two owner tools, both read every tick:

- ``[governor] order_file``: a TOML (``order = [...]``) or JSON (a list, or ``{"order": [...]}``)
  file listing task ids or card ids. Listed candidates are considered first, in that order.
  The order only decides who goes first: a listed task that is held does not stop the next one.
  Use ``after`` to make one task wait for another. The file's ``unlisted`` key says what happens
  to a candidate it does not list: ``"hold"`` (the default: it is never released while the file
  is in use) or ``"after"`` (released only once no listed task is still waiting to start; it
  then keeps its usual place: priority, quota pressure, id).

  An entry may also be a table (D75): ``{ task = 12, why = "...", after = [11] }``, or in the
  JSON a release script writes, ``{"id": 12, "why": "...", "after_done": 11}``. ``why`` is shown
  with the task's place and with its waits; ``after`` works like the card's. ``held = [...]``
  (same entries) lists tasks the owner holds back, with ``held_why`` as the reason of an entry
  that gives none: they are never released while listed. ``note`` is for the owner's comments.
  Any other key fails closed in TOML, which the owner writes for Trefoil. In JSON, which another
  tool may write with keys of its own, it is named once in a note and not read.
- ``after``: a card field (``after: [12, "level-07"]`` in the brief's front matter) or an
  ``AFTER.txt`` in the task folder (one entry per line). The task is never released before
  every task it names finished with success. A failed or killed predecessor keeps it held
  ("waiting: #N failed"); it is never failed on its behalf, unlike pueue's own ``--after``.

An entry is a queue task id (``12`` or ``#12``) or a name: the card's ``id`` in its front
matter, the task's label, or its task folder's name. Tasks whose ``after`` entries form a
cycle are refused with the cycle spelled out.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

AFTER_FILE = "AFTER.txt"
_ID = re.compile(r"^#?(\d+)$")
_READ_LIMIT = 256 * 1024


UNLISTED_HOLD = "hold"
UNLISTED_AFTER = "after"
UNLISTED = (UNLISTED_HOLD, UNLISTED_AFTER)


class OrderError(ValueError):
    """The order file exists but cannot be used: the governor holds every new release (fail closed)
    and says why."""


class OrderMissing(OrderError):
    """There is no file at the configured path: no order file is in use, the usual order applies."""


TOP_KEYS = ("order", "unlisted", "held", "held_why", "note")
ENTRY_KEYS = ("task", "id", "why", "after", "after_done", "note")  # "id" and "after_done": a release script's names


@dataclass(frozen=True)
class OrderFile:
    entries: tuple[str, ...]  # as strings ("12" for a task id), without repeats
    unlisted: str = UNLISTED_HOLD  # what happens to a candidate the file does not list
    why: dict[str, str] = field(default_factory=dict)  # entry -> its one-line reason, from a table entry
    after: dict[str, tuple[str, ...]] = field(default_factory=dict)  # entry -> the entries it waits for
    held: dict[str, str] = field(default_factory=dict)  # entry -> why the owner holds it (the held list)
    notes: tuple[str, ...] = ()  # keys of a JSON file that are not read, in words


def load_order(path: Path) -> tuple[str, ...]:
    """The entries of an order file, as strings (``"12"`` for a task id). Raises ``OrderError``."""
    return read_order_file(path).entries


def read_order_file(path: Path) -> OrderFile:
    """An order file's entries and its ``unlisted`` rule. Raises ``OrderError``."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(_READ_LIMIT + 1)
    except FileNotFoundError as exc:
        raise OrderMissing(f"order file {path} cannot be read: {exc}") from exc
    except OSError as exc:
        raise OrderError(f"order file {path} cannot be read: {exc}") from exc
    if len(raw) > _READ_LIMIT:
        raise OrderError(f"order file {path} is larger than {_READ_LIMIT // 1024} KB")
    text = raw.decode("utf-8", errors="replace")
    try:
        if path.suffix.lower() == ".json":
            data: Any = json.loads(text)
        else:
            data = tomllib.loads(text)
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        raise OrderError(f"order file {path} is not valid {'JSON' if path.suffix.lower() == '.json' else 'TOML'}: "
                         f"{exc}") from exc
    reader = _Reader(path, lenient=path.suffix.lower() == ".json")
    unlisted = UNLISTED_HOLD
    held_raw: Any = []
    held_why: Any = ""
    if isinstance(data, Mapping):
        for key in data:
            if key not in TOP_KEYS:
                reader.unknown(f"key {key!r}", TOP_KEYS)
        unlisted = data.get("unlisted", UNLISTED_HOLD)
        if unlisted not in UNLISTED:
            raise OrderError(f"order file {path}: unlisted must be \"hold\" or \"after\", not {unlisted!r}")
        held_raw = data.get("held", [])
        held_why = data.get("held_why", "")
        data = data.get("order")
    if not isinstance(data, list):
        raise OrderError(f"order file {path} must hold a list of task ids or card ids (TOML: order = [...])")
    if held_raw is None:
        held_raw = []
    if not isinstance(held_raw, list):
        raise OrderError(f"order file {path}: held must be a list of task ids, card ids or tables")
    if held_why is None:
        held_why = ""
    if not isinstance(held_why, str):
        raise OrderError(f"order file {path}: held_why must be text")
    entries: list[str] = []
    why: dict[str, str] = {}
    for item in data:
        entry, reason = reader.entry(item, "order")
        entries.append(entry)
        if reason:
            why.setdefault(entry, reason)
    held: dict[str, str] = {}
    for item in held_raw:
        entry, reason = reader.entry(item, "held")
        held.setdefault(entry, reason or " ".join(held_why.split()))
    return OrderFile(tuple(dict.fromkeys(entries)), unlisted, why, dict(reader.after), held,
                     tuple(dict.fromkeys(reader.notes)))


class _Reader:
    """Reads plain and table entries of one order file and collects each table's ``after``."""

    def __init__(self, path: Path, lenient: bool) -> None:
        self.path = path
        self.lenient = lenient  # JSON: unknown keys are named in a note, not refused
        self.after: dict[str, tuple[str, ...]] = {}
        self.notes: list[str] = []

    def unknown(self, what: str, known: Sequence[str]) -> None:
        if not self.lenient:
            raise OrderError(f"order file {self.path} has an unknown {what} (use {', '.join(known)})")
        self.notes.append(f"{what} is not read (Trefoil reads {', '.join(known)}); it is ignored")

    def entry(self, item: Any, where: str) -> tuple[str, str]:
        """``(entry, why)``: the entry as a string (``"12"`` for a task id) and its ``why``, or ``""``."""
        if not isinstance(item, Mapping):
            entry = normalize(item)
            if entry is None:
                raise OrderError(f"order file {self.path}: {item!r} is not a task id or a card id")
            return entry, ""
        named = [key for key in ("task", "id") if item.get(key) is not None]
        entry = normalize(item[named[0]]) if named else None
        if entry is None or (len(named) == 2 and normalize(item["id"]) != entry):
            raise OrderError(f"order file {self.path}: {where} entry {dict(item)!r} needs one task id or card id "
                             f"(task or id)")
        for key in item:
            if key not in ENTRY_KEYS:
                self.unknown(f"key {key!r} in {where} entry {entry!r}", ENTRY_KEYS)
        why = item.get("why")
        if why is not None and not isinstance(why, str):
            raise OrderError(f"order file {self.path}: why of {where} entry {entry!r} must be text")
        waits: list[str] = []
        for key in ("after", "after_done"):
            raw = item.get(key)
            if raw is None or raw == "":
                continue
            for value in raw if isinstance(raw, list) else [raw]:
                found = normalize(value)
                if found is None:
                    raise OrderError(f"order file {self.path}: {key} of {where} entry {entry!r}: {value!r} is not a "
                                     f"task id or a card id")
                waits.append(found)
        if waits:
            self.after[entry] = tuple(dict.fromkeys([*self.after.get(entry, ()), *waits]))
        return entry, " ".join((why or "").split())


def normalize(item: Any) -> str | None:
    """``12``, ``"12"`` and ``"#12"`` become ``"12"``; a name is stripped; anything else is None."""
    if isinstance(item, bool):
        return None
    if isinstance(item, int):
        return str(item) if item >= 0 else None
    if isinstance(item, str) and item.strip():
        text = item.strip()
        match = _ID.match(text)
        return match.group(1) if match else text
    return None


def parse_after(entries: Iterable[Any], source: str, notes: list[str]) -> tuple[str, ...]:
    """Normalized ``after`` entries; unusable ones are dropped with a note."""
    result: list[str] = []
    for item in entries:
        entry = normalize(item)
        if entry is None:
            notes.append(f"after entry {item!r} in {source} is not a task id or a card id; ignored")
        else:
            result.append(entry)
    return tuple(dict.fromkeys(result))


def after_lines(text: str) -> list[str]:
    """``AFTER.txt``: one entry per line. Blank lines and ``#`` comments are ignored, except that a
    line starting with ``#12`` names task 12; text after `` #`` on a line is a comment."""
    entries = []
    for line in text.splitlines():
        line = line.split(" #", 1)[0].strip()
        if not line:
            continue
        first = line.split()[0]
        if line.startswith("#"):
            if _ID.match(first):
                entries.append(first)
            continue
        entries.append(line)
    return entries


@dataclass
class Aliases:
    """Names that point to queue tasks: task ids, card ids, labels and task folder names."""

    by_name: dict[str, set[int]] = field(default_factory=dict)

    def add(self, name: str | None, task_id: int) -> None:
        if name and name.strip():
            self.by_name.setdefault(name.strip(), set()).add(task_id)

    def resolve(self, entry: str, known_ids: Iterable[int]) -> tuple[int | None, str]:
        """``(task id, "")`` or ``(None, why)``. A number is always a task id, present or not."""
        if entry.isdigit():
            return int(entry), ""
        ids = self.by_name.get(entry, set())
        if len(ids) == 1:
            return next(iter(ids)), ""
        if not ids:
            return None, f"'{entry}' names no task in the queue (no task id, card id, label or folder of that name)"
        listed = ", ".join(f"#{task_id}" for task_id in sorted(ids))
        return None, f"'{entry}' names more than one task ({listed}); use a task id"


def find_cycles(edges: Mapping[int, Sequence[int]]) -> dict[int, tuple[int, ...]]:
    """Every task that lies on a cycle of ``after`` edges, mapped to the shortest cycle
    through it (``(a, b, a)`` for a waits for b waits for a). Iterative, so a long chain of
    ``after`` links cannot reach Python's recursion limit."""
    on_cycle: dict[int, tuple[int, ...]] = {}
    for component in _components(edges):
        members = set(component)
        if len(members) == 1:
            node = component[0]
            if node in edges.get(node, ()):
                on_cycle[node] = (node, node)
            continue
        for node in sorted(members):
            on_cycle[node] = _shortest_cycle(edges, node, members)
    return on_cycle


def _components(edges: Mapping[int, Sequence[int]]) -> list[list[int]]:
    """Strongly connected components of the graph (Tarjan's algorithm, with an explicit stack).
    Only nodes that are keys of ``edges`` are followed."""
    index: dict[int, int] = {}
    low: dict[int, int] = {}
    on_stack: set[int] = set()
    stack: list[int] = []
    found: list[list[int]] = []
    counter = 0
    for root in sorted(edges):
        if root in index:
            continue
        work = [(root, iter(edges.get(root, ())))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, successors = work[-1]
            advanced = False
            for nxt in successors:
                if nxt not in edges:
                    continue
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(edges.get(nxt, ()))))
                    advanced = True
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                found.append(component)
    return found


def _shortest_cycle(edges: Mapping[int, Sequence[int]], start: int, members: set[int]) -> tuple[int, ...]:
    """The shortest path from ``start`` back to itself inside one component (breadth first)."""
    previous: dict[int, int] = {}
    frontier = [start]
    while frontier:
        following = []
        for node in frontier:
            for nxt in edges.get(node, ()):
                if nxt not in members:
                    continue
                if nxt == start:
                    path = [node]
                    while path[-1] != start:
                        path.append(previous[path[-1]])
                    return (*reversed(path), start)
                if nxt not in previous:
                    previous[nxt] = node
                    following.append(nxt)
        frontier = following
    return (start, start)  # not reached: every member of a component of two or more lies on a cycle


def describe_cycle(cycle: Sequence[int]) -> str:
    return " -> ".join(f"#{task_id}" for task_id in cycle)
