"""The canary tasks. Each has a prompt, a small JSON answer and a seeded simulator that scores it.

An answer is data: a handful of numbers that the simulator interprets. Nothing a
model writes is ever executed (see DECISIONS.md). Scores are in [0, 1] and, for a
given answer and seed, always the same.
"""

from __future__ import annotations

import json
import random
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass

DEFAULT_SEED = 20260101


class AnswerError(ValueError):
    """The answer is not the JSON object the task asked for."""


@dataclass(frozen=True)
class Field:
    name: str
    low: float
    high: float
    whole: bool = False

    def describe(self) -> str:
        kind = "whole number" if self.whole else "number"
        return f'"{self.name}": {kind} from {self.low:g} to {self.high:g}'


@dataclass(frozen=True)
class CanaryTask:
    id: str
    title: str
    rules: str
    fields: tuple[Field, ...]
    simulate: Callable[[Mapping[str, float], random.Random], float]

    @property
    def prompt(self) -> str:
        keys = ",\n".join(f"  {field.describe()}" for field in self.fields)
        return (
            f"{self.rules}\n\n"
            "Answer with one JSON object and nothing else. It must have exactly these keys:\n"
            f"{{\n{keys}\n}}\n"
        )

    def parse(self, text: str) -> dict[str, float]:
        """The answer object found in a model's reply, checked against the task's fields."""
        document = _last_json_object(text)
        if document is None:
            raise AnswerError("no JSON object in the answer")
        names = {field.name for field in self.fields}
        problems = [f"unknown key '{key}'" for key in document if key not in names]
        values: dict[str, float] = {}
        for field in self.fields:
            value = document.get(field.name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                problems.append(f"'{field.name}' must be a number")
            elif value != value or not field.low <= value <= field.high:
                problems.append(f"'{field.name}' must be from {field.low:g} to {field.high:g}")
            elif field.whole and value != int(value):
                problems.append(f"'{field.name}' must be a whole number")
            else:
                values[field.name] = int(value) if field.whole else float(value)
        if problems:
            raise AnswerError("; ".join(problems))
        return values

    def score(self, answer: Mapping[str, float], seed: int = DEFAULT_SEED) -> float:
        return round(min(1.0, max(0.0, self.simulate(answer, random.Random(seed)))), 6)


def _last_json_object(text: str) -> dict | None:
    """The last top-level ``{...}`` in the text that parses as a JSON object."""
    decoder = json.JSONDecoder()
    found = None
    position = text.find("{")
    while position != -1:
        try:
            value, end = decoder.raw_decode(text, position)
        except ValueError:
            position = text.find("{", position + 1)
            continue
        if isinstance(value, dict):
            found = value
        position = text.find("{", end)
    return found


# -- 1. adaptive card opponent --------------------------------------------------------------

_OPPONENT_RULES = """\
Design an adaptive opponent for a card game.

A match has 9 rounds. Rounds 3, 6 and 9 are key rounds worth 2 points; the others are worth 1.
Each round both sides draw 3 cards valued 1 to 13 and play one; the higher card takes the round's
points, equal cards give nothing. The side with more points wins the match; equal points are
decided by a coin flip.

A human player plays their best card with probability equal to their skill, otherwise a random
card from their hand. Skills range evenly from 0.2 to 0.9 over 30 players, and each plays 100 matches.

Your opponent plays its best card with probability `effort`, otherwise its worst card. Before each
match it sets effort = base_effort + gain * (recent - 0.5), clipped to 0..1, where `recent` is the
player's win rate over their last `window` matches (0.5 before any match). In key rounds it uses
`key_round_effort` instead.

Score = (share of players whose win rate over matches 21 to 100 is from 0.40 to 0.60)
      * min(1, share of key rounds in which the opponent played its best card / 0.9).
So the opponent must keep every player near an even win rate and still play seriously in key rounds."""


def _opponent(answer: Mapping[str, float], rng: random.Random) -> float:
    players, matches, warmup, key_rounds = 30, 100, 20, (2, 5, 8)
    in_band = key_total = key_serious = 0
    for index in range(players):
        skill = 0.2 + 0.7 * index / (players - 1)
        recent: deque[int] = deque(maxlen=int(answer["window"]))
        wins = 0
        for match in range(matches):
            rate = sum(recent) / len(recent) if recent else 0.5
            effort = min(1.0, max(0.0, answer["base_effort"] + answer["gain"] * (rate - 0.5)))
            ours = theirs = 0
            for round_number in range(9):
                key = round_number in key_rounds
                player_hand = [rng.randint(1, 13) for _ in range(3)]
                opponent_hand = [rng.randint(1, 13) for _ in range(3)]
                player_card = max(player_hand) if rng.random() < skill else rng.choice(player_hand)
                serious = rng.random() < (answer["key_round_effort"] if key else effort)
                opponent_card = max(opponent_hand) if serious else min(opponent_hand)
                if key:
                    key_total += 1
                    key_serious += serious
                if player_card > opponent_card:
                    theirs += 2 if key else 1
                elif opponent_card > player_card:
                    ours += 2 if key else 1
            won = theirs > ours or (theirs == ours and rng.random() < 0.5)
            recent.append(int(won))
            if match >= warmup:
                wins += won
        in_band += 0.40 <= wins / (matches - warmup) <= 0.60
    return (in_band / players) * min(1.0, (key_serious / key_total) / 0.9)


# -- 2. pity curve for rare drops -----------------------------------------------------------

_PITY_RULES = """\
Design the drop-rate curve for a rare item in a game with a pity system.

On the k-th pull since the last drop the chance of a drop is `base_rate` while k < soft_pity_start,
then base_rate + ramp * (k - soft_pity_start + 1), capped at 1. On pull `hard_pity` a drop is certain.
After a drop, k starts again at 1.

The simulation makes pulls until 4000 drops have happened and scores three goals, multiplied:
- pace: 1 - |average pulls per drop - 50| / 10, at least 0;
- early luck: min(1, share of drops that happen on pull 39 or earlier / 0.30);
- no long droughts: 1 if no drop needed more than 80 pulls, otherwise 1 - (longest - 80) / 40, at least 0."""


def _pity(answer: Mapping[str, float], rng: random.Random) -> float:
    drops, total, early, longest = 4000, 0, 0, 0
    soft, hard = int(answer["soft_pity_start"]), int(answer["hard_pity"])
    for _ in range(drops):
        pull = 0
        while True:
            pull += 1
            chance = answer["base_rate"] if pull < soft else answer["base_rate"] + answer["ramp"] * (pull - soft + 1)
            if pull >= hard or rng.random() < chance:
                break
        total += pull
        early += pull <= 39
        longest = max(longest, pull)
    pace = max(0.0, 1 - abs(total / drops - 50) / 10)
    luck = min(1.0, (early / drops) / 0.30)
    drought = 1.0 if longest <= 80 else max(0.0, 1 - (longest - 80) / 40)
    return pace * luck * drought


# -- 3. rating update schedule --------------------------------------------------------------

_RATING_RULES = """\
Design the update schedule for an Elo-style rating system.

60 players have hidden true strengths (normally distributed, mean 1500, standard deviation 200) and
all start at rating 1500. 3000 matches are played between random pairs. A beats B with probability
1 / (1 + 10 ** ((strength_B - strength_A) / 400)). Before each match the system predicts A's chance
from the current ratings with the same formula, then updates both ratings by K * (result - prediction),
where each player uses their own K = k_final + (k_initial - k_final) * max(0, 1 - games_played / settle_games).

The score compares the mean squared error of your predictions with a coin flip (0.25) and with an
oracle that knows the true strengths: score = (0.25 - yours) / (0.25 - oracle), clipped to 0..1, then
squared. Ratings must settle fast for new players and stay steady once known."""


def _rating(answer: Mapping[str, float], rng: random.Random) -> float:
    players, matches = 60, 3000
    strength = [rng.gauss(1500, 200) for _ in range(players)]
    rating = [1500.0] * players
    games = [0] * players
    ours = oracle = 0.0
    for _ in range(matches):
        a, b = rng.sample(range(players), 2)
        truth = 1 / (1 + 10 ** ((strength[b] - strength[a]) / 400))
        predicted = 1 / (1 + 10 ** ((rating[b] - rating[a]) / 400))
        result = 1.0 if rng.random() < truth else 0.0
        ours += (result - predicted) ** 2
        oracle += (result - truth) ** 2
        for player, sign in ((a, 1), (b, -1)):
            k = answer["k_final"] + (answer["k_initial"] - answer["k_final"]) * max(0.0, 1 - games[player] / answer["settle_games"])
            rating[player] += sign * k * (result - predicted)
            games[player] += 1
    gain = (0.25 - ours / matches) / (0.25 - oracle / matches)
    return min(1.0, max(0.0, gain)) ** 2


TASKS: tuple[CanaryTask, ...] = (
    CanaryTask(
        "adaptive-opponent",
        "Adaptive card opponent that keeps win rates in a band and plays key rounds seriously",
        _OPPONENT_RULES,
        (Field("base_effort", 0, 1), Field("gain", 0, 5), Field("key_round_effort", 0, 1), Field("window", 1, 50, whole=True)),
        _opponent,
    ),
    CanaryTask(
        "pity-curve",
        "Rare-drop pity curve that hits a pace, allows early luck and prevents droughts",
        _PITY_RULES,
        (Field("base_rate", 0.001, 0.2), Field("soft_pity_start", 1, 200, whole=True), Field("ramp", 0, 1), Field("hard_pity", 1, 200, whole=True)),
        _pity,
    ),
    CanaryTask(
        "rating-schedule",
        "Rating update schedule that predicts match results almost as well as an oracle",
        _RATING_RULES,
        (Field("k_initial", 1, 200), Field("k_final", 1, 200), Field("settle_games", 1, 500, whole=True)),
        _rating,
    ),
)


def get_task(task_id: str) -> CanaryTask:
    for task in TASKS:
        if task.id == task_id:
            return task
    raise KeyError(task_id)
