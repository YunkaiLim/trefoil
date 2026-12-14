"""The tool registry: every proposed tool, its state, its evidence and how often it is used.

States: ``proposed`` (waiting for approval), ``enabled`` (served over MCP),
``disabled`` (switched off by the user) and ``retired`` (kept for the record,
never served, never proposed again). The SQLite table is the truth; each live
tool is also written to ``.trefoil/tools/<domain>/<name>.json`` so it can be read
and reviewed as a file.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from trefoil.crystallizer import classify as classifier
from trefoil.crystallizer.mining import Proposal, estimate_tokens
from trefoil.crystallizer.tools import ReplayResult, replay
from trefoil.crystallizer.transcripts import Session
from trefoil.store import open_db, transaction
from trefoil.timeutil import Clock, from_iso, to_iso, utcnow

PROPOSED, ENABLED, DISABLED, RETIRED = "proposed", "enabled", "disabled", "retired"
STATES = (PROPOSED, ENABLED, DISABLED, RETIRED)
_MODELS_KEY = "crystallizer.models"


class RegistryError(Exception):
    """A registry request that cannot be carried out, with a message for the user."""


@dataclass(frozen=True)
class Tool:
    name: str
    signature: str
    domain: str
    classification: str
    state: str
    definition: dict[str, Any]
    replay_passed: bool
    occurrences: int
    sessions: int
    vendors: tuple[str, ...]
    models: dict[str, int]
    tokens_before: int
    tokens_after: int
    definition_tokens: int
    uses: int
    last_used_at: datetime | None
    last_seen_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @property
    def saved_per_use(self) -> int:
        return max(0, self.tokens_before - self.tokens_after)

    @property
    def description(self) -> str:
        return str(self.definition.get("description", ""))

    def commands(self) -> list[str]:
        """Each step as one readable line, inputs shown as ``<name>``."""
        return [
            " ".join(token if isinstance(token, str) else f"{token.get('prefix', '')}<{token['param']}>" for token in step["argv"])
            for step in self.definition["steps"]
        ]


@dataclass(frozen=True)
class Recorded:
    tool: Tool
    new: bool
    replay: ReplayResult


@dataclass(frozen=True)
class Flag:
    tool: str
    kind: str  # unused | duplicate | superseded
    message: str


class Registry:
    def __init__(self, db_path: Path, tools_dir: Path, clock: Clock = utcnow) -> None:
        self.db_path = Path(db_path)
        self.tools_dir = Path(tools_dir)
        self.clock = clock

    # -- writing ------------------------------------------------------------------------------

    def record(self, proposals: Iterable[Proposal], auto_enable_read_only: bool = True) -> list[Recorded]:
        """Classify, replay and store proposals. Known tools keep their name and their state."""
        recorded: list[Recorded] = []
        now = to_iso(self.clock())
        for proposal in proposals:
            proposal.classification, proposal.reasons = classifier.classify(proposal.steps)
            with open_db(self.db_path) as conn, transaction(conn):
                known = conn.execute("SELECT name, state, classification FROM tools WHERE signature = ?", (proposal.signature,)).fetchone()
                if known:
                    proposal.name = known["name"]
                else:
                    proposal.name = _free_name(proposal.name, {row["name"] for row in conn.execute("SELECT name FROM tools")})
                definition = proposal.definition()
                outcome = replay(definition)
                may_enable = auto_enable_read_only and proposal.classification == classifier.READ_ONLY and outcome.passed
                evidence = (
                    proposal.classification,
                    json.dumps(definition, sort_keys=True),
                    int(outcome.passed),
                    proposal.occurrences,
                    proposal.sessions,
                    json.dumps(proposal.vendors),
                    json.dumps(proposal.models, sort_keys=True),
                    proposal.tokens_before,
                    proposal.tokens_after,
                    _definition_tokens(definition),
                    proposal.last_seen or None,
                    now,
                )
                if known:
                    state = ENABLED if known["state"] == PROPOSED and may_enable else known["state"]
                    if known["state"] == ENABLED and (not outcome.passed or known["classification"] != proposal.classification):
                        state = PROPOSED  # an enabled tool whose replay no longer passes goes back for review
                    conn.execute(
                        "UPDATE tools SET classification = ?, definition_json = ?, replay_passed = ?, occurrences = ?,"
                        " sessions = ?, vendors_json = ?, models_json = ?, tokens_before = ?, tokens_after = ?,"
                        " definition_tokens = ?, last_seen_at = ?, updated_at = ?, state = ? WHERE name = ?",
                        (*evidence, state, proposal.name),
                    )
                else:
                    conn.execute(
                        "INSERT INTO tools (classification, definition_json, replay_passed, occurrences, sessions,"
                        " vendors_json, models_json, tokens_before, tokens_after, definition_tokens, last_seen_at,"
                        " updated_at, name, signature, domain, state, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (*evidence, proposal.name, proposal.signature, proposal.domain, ENABLED if may_enable else PROPOSED, now),
                    )
            tool = self.get(proposal.name)
            self._export(tool)
            recorded.append(Recorded(tool, new=not known, replay=outcome))
        return recorded

    def note_models(self, sessions: Sequence[Session]) -> None:
        """Remember how many sessions each model has in the mined transcripts, and when it first appeared."""
        models: dict[str, dict[str, Any]] = {}
        for session in sessions:
            entry = models.setdefault(session.model or "unknown", {"sessions": 0, "first_seen": ""})
            entry["sessions"] += 1
            if session.started and (not entry["first_seen"] or to_iso(session.started) < entry["first_seen"]):
                entry["first_seen"] = to_iso(session.started)
        with open_db(self.db_path) as conn, transaction(conn):
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_MODELS_KEY, json.dumps(models, sort_keys=True)),
            )

    def approve(self, name: str) -> Tool:
        tool = self.get(name)
        if tool.state == ENABLED:
            return tool
        if tool.state == RETIRED:
            raise RegistryError(f"{tool.name} is retired and cannot be enabled again")
        outcome = replay(tool.definition)
        if not outcome.passed:
            raise RegistryError(f"{tool.name} cannot be enabled: its replay test fails ({'; '.join(outcome.problems)})")
        return self._set_state(tool.name, ENABLED)

    def disable(self, name: str) -> Tool:
        tool = self.get(name)
        if tool.state == RETIRED:
            raise RegistryError(f"{tool.name} is already retired")
        return self._set_state(tool.name, DISABLED)

    def retire(self, name: str) -> Tool:
        return self._set_state(self.get(name).name, RETIRED)

    def record_use(self, name: str) -> None:
        with open_db(self.db_path) as conn, transaction(conn):
            conn.execute("UPDATE tools SET uses = uses + 1, last_used_at = ? WHERE name = ?", (to_iso(self.clock()), name))

    def set_replay(self, name: str, passed: bool) -> None:
        with open_db(self.db_path) as conn, transaction(conn):
            conn.execute("UPDATE tools SET replay_passed = ? WHERE name = ?", (int(passed), name))

    # -- reading ------------------------------------------------------------------------------

    def get(self, name: str) -> Tool:
        with open_db(self.db_path) as conn:
            row = conn.execute("SELECT * FROM tools WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise RegistryError(f"no tool named '{name}'")
        return _tool(row)

    def list(self, states: Sequence[str] | None = None, domain: str | None = None) -> list[Tool]:
        """Tools ordered by domain, then most used first."""
        with open_db(self.db_path) as conn:
            rows = conn.execute("SELECT * FROM tools ORDER BY domain, uses DESC, name").fetchall()
        tools = [_tool(row) for row in rows]
        return [tool for tool in tools if (states is None or tool.state in states) and (domain is None or tool.domain == domain)]

    def model_stats(self) -> dict[str, dict[str, Any]]:
        with open_db(self.db_path) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (_MODELS_KEY,)).fetchone()
        return json.loads(row["value"]) if row else {}

    def review(self, unused_days: int = 30, superseded_min_sessions: int = 5) -> list[Flag]:
        """Tools that look unused, duplicate or no longer needed by the newest model. Flags only; nothing changes."""
        flags: list[Flag] = []
        now = self.clock()
        live = self.list(states=(PROPOSED, ENABLED, DISABLED))
        for tool in live:
            if tool.state == ENABLED:
                last = tool.last_used_at or tool.created_at
                days = (now - last).days
                if days >= unused_days:
                    message = f"never used in the {days} days since it was added" if tool.uses == 0 else f"last used {days} days ago"
                    flags.append(Flag(tool.name, "unused", message))
        for tool in live:
            for other in live:
                if other.name != tool.name and _contains(other, tool):
                    flags.append(Flag(tool.name, "duplicate", f"its steps are all part of {other.name}"))
                    break
        stats = {model: entry for model, entry in self.model_stats().items() if entry.get("first_seen")}
        if stats:
            newest = max(stats, key=lambda model: stats[model]["first_seen"])
            if stats[newest]["sessions"] >= superseded_min_sessions:
                for tool in live:
                    if tool.models and not tool.models.get(newest):
                        flags.append(
                            Flag(tool.name, "superseded", f"never needed in {stats[newest]['sessions']} sessions of the newest model ({newest})")
                        )
        return sorted(flags, key=lambda flag: (flag.tool, flag.kind))

    def savings(self) -> dict[str, Any]:
        """Estimated tokens saved per tool and in total. See DECISIONS.md for the method."""
        rows = []
        for tool in self.list(states=(PROPOSED, ENABLED, DISABLED)):
            rows.append(
                {
                    "name": tool.name,
                    "domain": tool.domain,
                    "state": tool.state,
                    "tokens_before": tool.tokens_before,
                    "tokens_after": tool.tokens_after,
                    "saved_per_use": tool.saved_per_use,
                    "uses": tool.uses,
                    "saved": tool.saved_per_use * tool.uses,
                    "seen_in_transcripts": tool.occurrences,
                    "would_have_saved": tool.saved_per_use * tool.occurrences,
                    "definition_tokens": tool.definition_tokens,
                }
            )
        return {
            "method": "estimate: 4 characters per token; includes estimated output re-reads and response envelopes for separate calls vs one combined response",
            "tools": rows,
            "total_saved": sum(row["saved"] for row in rows),
            "total_would_have_saved": sum(row["would_have_saved"] for row in rows),
        }

    # -- internals ----------------------------------------------------------------------------

    def _set_state(self, name: str, state: str) -> Tool:
        with open_db(self.db_path) as conn, transaction(conn):
            conn.execute("UPDATE tools SET state = ?, updated_at = ? WHERE name = ?", (state, to_iso(self.clock()), name))
        tool = self.get(name)
        self._export(tool)
        return tool

    def _export(self, tool: Tool) -> None:
        path = self.tools_dir / tool.domain / f"{tool.name}.json"
        if tool.state == RETIRED:
            path.unlink(missing_ok=True)
            if path.parent.is_dir() and not any(path.parent.iterdir()):
                shutil.rmtree(path.parent, ignore_errors=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        document = {"state": tool.state, "replay_passed": tool.replay_passed, **tool.definition}
        path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def _tool(row: Mapping[str, Any]) -> Tool:
    return Tool(
        name=row["name"],
        signature=row["signature"],
        domain=row["domain"],
        classification=row["classification"],
        state=row["state"],
        definition=json.loads(row["definition_json"]),
        replay_passed=bool(row["replay_passed"]),
        occurrences=row["occurrences"],
        sessions=row["sessions"],
        vendors=tuple(json.loads(row["vendors_json"])),
        models=json.loads(row["models_json"]),
        tokens_before=row["tokens_before"],
        tokens_after=row["tokens_after"],
        definition_tokens=row["definition_tokens"],
        uses=row["uses"],
        last_used_at=from_iso(row["last_used_at"]) if row["last_used_at"] else None,
        last_seen_at=from_iso(row["last_seen_at"]) if row["last_seen_at"] else None,
        created_at=from_iso(row["created_at"]),
        updated_at=from_iso(row["updated_at"]),
    )


def _definition_tokens(definition: Mapping[str, Any]) -> int:
    listed = {key: definition[key] for key in ("name", "description", "input_schema")}
    return estimate_tokens(json.dumps(listed))


def _free_name(base: str, taken: set[str]) -> str:
    name, counter = base, 2
    while name in taken:
        name, counter = f"{base}_{counter}", counter + 1
    return name


def _step_covers(wide: Sequence[Any], narrow: Sequence[Any]) -> bool:
    """True when every command ``narrow`` can run, ``wide`` can run too (an input covers any literal)."""
    if len(wide) != len(narrow):
        return False
    for ours, theirs in zip(wide, narrow, strict=True):
        if isinstance(ours, str):
            if ours != theirs:
                return False
        elif isinstance(theirs, str):
            if not theirs.startswith(ours.get("prefix", "")):
                return False
        elif ours.get("prefix", "") != theirs.get("prefix", ""):
            return False
    return True


def _contains(big: Tool, small: Tool) -> bool:
    """True when the steps of ``small`` appear, in order and next to each other, inside ``big``."""
    wide = [step["argv"] for step in big.definition["steps"]]
    narrow = [step["argv"] for step in small.definition["steps"]]
    return any(
        all(_step_covers(wide[start + offset], step) for offset, step in enumerate(narrow))
        for start in range(len(wide) - len(narrow) + 1)
    )
