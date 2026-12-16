"""The games the arena knows, by name."""

from __future__ import annotations

from importlib import import_module

from trefoil.arena.game import Game

_MODULES = {
    "duel": "trefoil.arena.games.duel", "skirmish": "trefoil.arena.games.skirmish", "tower": "trefoil.arena.games.tower",
    "raid": "trefoil.arena.games.raid", "market": "trefoil.arena.games.market",
    "exchange": "trefoil.arena.games.exchange", "exchange-chat": "trefoil.arena.games.exchange",
    "exchange-ban": "trefoil.arena.games.exchange",
}
_OBJECTS = {"exchange-chat": "CHAT", "exchange-ban": "BAN"}  # every other name is its module's ``GAME``


def names() -> list[str]:
    return list(_MODULES)


def get(name: str) -> Game:
    """The game called ``name``; KeyError when there is none."""
    return getattr(import_module(_MODULES[name]), _OBJECTS.get(name, "GAME"))
