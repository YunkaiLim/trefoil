"""Where the arena keeps its records, and its settings.

Everything is under ``<state dir>/arena``: the bots each lane handed in, one append-only
ledger of matches, the few match logs a lane is shown before it revises, replays and the
page. Nothing here is read by routing, seats or the score ledger."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trefoil.arena.game import Game
from trefoil.config import ConfigError

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
LEDGER_LIMIT = 64 * 1024 * 1024  # bytes of the match ledger a report reads, newest first


def arena_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "arena"


def matches_path(state_dir: Path) -> Path:
    return arena_dir(state_dir) / "matches.jsonl"


def bots_dir(state_dir: Path, game: str, lane: str = "") -> Path:
    base = arena_dir(state_dir) / "bots" / game
    return base / lane if lane else base


def logs_dir(state_dir: Path, game: str, lane: str, round_number: int) -> Path:
    return arena_dir(state_dir) / "logs" / game / lane / f"r{round_number}"


def replays_dir(state_dir: Path, game: str) -> Path:
    return arena_dir(state_dir) / "replays" / game


def market_pool_path(state_dir: Path) -> Path:
    return arena_dir(state_dir) / "market" / "pool.json"


def page_path(state_dir: Path) -> Path:
    return arena_dir(state_dir) / "playground.html"


_WHOLE = {  # key: smallest value
    "seeds": 1, "seed": 0, "move_ms": 10, "load_ms": 100, "memory_mb": 32, "write_timeout_seconds": 10,
    "live_timeout_seconds": 10, "live_matches": 1, "live_max_calls": 1, "log_samples": 0, "analyze_every": 0,
    "min_matches": 1, "revisions": 0,
}


@dataclass(frozen=True)
class ArenaSettings:
    """The ``[arena]`` table. Every key is optional."""

    seeds: int = 20  # seeds per pairing; each seed is played once per seat order
    seed: int = 1  # the first seed; fixed, so rounds and lanes meet the same matches
    move_ms: int = 250  # a bot's clock for one decision
    load_ms: int = 5000  # a bot's clock to start
    memory_mb: int = 256  # a bot's memory limit; a bot that cannot be given it is not played (D79)
    write_timeout_seconds: int = 900  # one bot-writing call to a lane's CLI
    live_timeout_seconds: int = 300  # one live decision
    live_matches: int = 2
    live_max_calls: int = 150  # per live match
    log_samples: int = 6  # of its own matches a lane sees before it revises
    analyze_every: int = 4  # every Nth seed gets the referee's one-step analysis (0: none)
    min_matches: int = 20  # fewer than this and a report says "not enough data"
    confidence: float = 0.9
    revisions: int | None = None  # None: each game's own number
    token_caps: Mapping[str, int] = field(default_factory=dict)  # game name -> cap; default: the game's own
    render_test: bool = False  # the optional viewer-writing test; off until the owner turns it on
    market_edition: str = ""  # which month's markets the paper-trading games draw ("2026-12"); "": the pool's own
    market_pool: str = ""  # a pool file built by ``trefoil arena market build``; "": the one under the state folder

    @classmethod
    def from_table(cls, table: Mapping[str, Any]) -> ArenaSettings:
        problems = [f"[arena] unknown key '{key}'" for key in table if key not in cls.__dataclass_fields__]
        values: dict[str, Any] = {}
        for key, value in table.items():
            if key in _WHOLE:
                if isinstance(value, bool) or not isinstance(value, int) or value < _WHOLE[key]:
                    problems.append(f"[arena] {key} must be a whole number of at least {_WHOLE[key]}")
                else:
                    values[key] = value
            elif key == "confidence":
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.5 <= value < 1:
                    problems.append("[arena] confidence must be a number from 0.5 to below 1")
                else:
                    values[key] = float(value)
            elif key == "render_test":
                if not isinstance(value, bool):
                    problems.append("[arena] render_test must be true or false")
                else:
                    values[key] = value
            elif key in ("market_edition", "market_pool"):
                if not isinstance(value, str) or len(value) > 500 or (key == "market_edition" and not (
                        value == "" or NAME.fullmatch(value))):
                    problems.append(f"[arena] {key} must be text" + (
                        " of letters, digits, '-' and '_'" if key == "market_edition" else ""))
                else:
                    values[key] = value
            elif key == "token_caps":
                if not isinstance(value, Mapping) or any(
                    isinstance(cap, bool) or not isinstance(cap, int) or cap < 50 for cap in value.values()
                ):
                    problems.append("[arena] token_caps must map game names to whole numbers of at least 50")
                else:
                    values[key] = dict(value)
        if problems:
            raise ConfigError(problems)
        return cls(**values)

    def cap(self, game: Game) -> int:
        return int(self.token_caps.get(game.name, game.token_cap))

    def rounds(self, game: Game) -> int:
        """How many times a lane may revise its bot for this game."""
        return game.revisions if self.revisions is None else self.revisions
