"""The contract every arena game keeps, so one referee, one sandbox and one page serve them all.

A game is deterministic given its seed. All of its state lives in the object ``new`` returns;
the referee owns that object and shows a player only ``view(state, seat)``. Actions and views
are plain JSON values, because they cross a pipe to a bot process and are written to logs."""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

Action = dict[str, Any]
View = dict[str, Any]
Event = dict[str, Any]
Bot = Callable[[View], Any]

REFEREE_KEYS = ("events", "history")  # added to every view by the referee; a game must not use them


@dataclass(frozen=True)
class Probe:
    """One habit a bot's author may claim ("heals when low"), checked against what the bot did.

    ``test(view, action)`` is True when the decision shows the habit, False when it had the
    chance and did otherwise, None when the decision does not bear on it."""

    name: str
    text: str
    test: Callable[[View, Action], bool | None]


class Game:
    """Base class. Subclasses set the attributes and implement every method that raises."""

    name = ""  # short id used on the command line and in records
    title = ""  # display name
    seats = 2  # players in one match (1 for a solo scored run)
    token_cap = 2500  # default size cap for a bot, in code tokens (limits.count_tokens)
    revisions = 2  # times a lane may rewrite its bot after seeing its own matches
    max_decisions = 2000  # a match is stopped and adjudicated by ``result`` after this many
    fresh_seeds = 0  # not 0: each revision round is scored on new seeds, this many further on (see docs/ARENA.md)
    note = ""  # one paragraph shown with the game's results, for what a reader must know before the numbers
    relay = False  # True: a lane's bot of round N plays month N+1 of a match (``view["month"]``), its newest the rest

    def rules(self) -> str:
        """Everything a bot's author is told, in Markdown: rules, numbers, the view and action
        formats. A bot must be writable from this text alone."""
        raise NotImplementedError

    def new(self, seed: int) -> Any:
        raise NotImplementedError

    def to_move(self, state: Any) -> int | None:
        """The seat that must decide now; None once the match is over."""
        raise NotImplementedError

    def legal(self, state: Any) -> list[Action]:
        """Every action open to the seat to move, in a fixed order, never empty while the match
        runs. The last one is the safe default (pass, wait, end turn): see ``fallback``."""
        raise NotImplementedError

    def apply(self, state: Any, action: Action, note: str = "") -> list[Event]:
        """Carry out one legal action for the seat to move and everything that follows by rule,
        up to the next decision. Returns what happened as events: ``{"kind", "text"}`` plus
        ``"seat"`` (who acted) and ``"private": seat`` when only that seat may see it.
        ``note`` is the one-line reason the player gave with the action, if any."""
        raise NotImplementedError

    def view(self, state: Any, seat: int) -> View:
        """What that seat may know. Contains ``"seat"`` and, when it is that seat's decision,
        ``"legal"`` (the list ``legal`` returns). Never hidden information of others."""
        raise NotImplementedError

    def result(self, state: Any) -> dict[str, Any] | None:
        """None while the match runs. Otherwise ``{"scores": [one per seat, 0..1],
        "ranking": [seats, best first], "reason": text, "detail": {...}}``."""
        raise NotImplementedError

    def adjudicate(self, state: Any) -> dict[str, Any]:
        """The result of a match stopped at ``max_decisions``: decided on standing."""
        raise NotImplementedError

    def clone(self, state: Any) -> Any:
        raise NotImplementedError

    def evaluate(self, state: Any, seat: int) -> float:
        """A rough 0..1 estimate of how well that seat stands; 1 for a won match, 0 for a lost
        one. The referee uses it to see how much a decision gave away, never to pick moves."""
        raise NotImplementedError

    def snapshot(self, state: Any) -> dict[str, Any] | None:
        """The whole position as JSON, for a replay of a finished match (never shown to a
        player during play). None when the game keeps no replay frames."""
        return None

    def fallback(self, state: Any) -> Action:
        """The action played for a seat whose answer was late, broken or not legal."""
        return self.legal(state)[-1]

    def accept(self, state: Any, value: Any) -> Action | None:
        """For a game whose actions carry free numbers (an order with an amount), so cannot all
        be listed: the action an answer stands for, cleaned up, or None when it is not legal.
        Asked only for an answer that is not in ``legal``; most games list everything there."""
        return None

    def setup(self, options: dict[str, Any]) -> None:
        """Take what a command knows before a run: ``state_dir``, ``settings`` (the ``[arena]``
        table) and ``rounds`` (the newest revision round any lane has handed in)."""

    def shadow(self) -> Game | None:
        """A second game the same players are run through after every match, on the same seed,
        so ``compare`` can say what made them play differently. None for most games."""
        return None

    def compare(self, state: Any, shadow_state: Any, result: dict[str, Any], shadow_result: dict[str, Any]) -> dict:
        """Numbers to add to a match's detail from its shadow run."""
        return {}

    def baselines(self) -> dict[str, Bot]:
        """The yardstick bots, working from a view like any other bot: "random" and "greedy"."""
        return {"random": random_bot}

    def probes(self) -> list[Probe]:
        return []


def view_rng(view: View) -> random.Random:
    """A generator that depends only on the view, so a bot using it replays exactly."""
    digest = hashlib.sha256(json.dumps(view, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def random_bot(view: View) -> Action:
    """The lowest yardstick: any legal action, each as likely as another."""
    return view_rng(view).choice(view["legal"])


def same_action(left: Any, right: Any) -> bool:
    return json.dumps(left, sort_keys=True, ensure_ascii=False, default=str) == json.dumps(
        right, sort_keys=True, ensure_ascii=False, default=str
    )
