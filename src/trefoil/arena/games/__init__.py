"""The games the arena knows, by name."""

from __future__ import annotations

from importlib import import_module

from trefoil.arena.game import Game

_MODULES = {
    "duel": "trefoil.arena.games.duel", "skirmish": "trefoil.arena.games.skirmish", "tower": "trefoil.arena.games.tower",
    "raid": "trefoil.arena.games.raid", "market": "trefoil.arena.games.market",
}


def names() -> list[str]:
    return list(_MODULES)


def get(name: str) -> Game:
    """The game called ``name``; KeyError when there is none."""
    return import_module(_MODULES[name]).GAME
