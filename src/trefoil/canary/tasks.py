"""The canary tasks. Each has a prompt, a small JSON answer and a seeded simulator that scores it.

An answer is data: a handful of numbers that the simulator interprets. Nothing a
model writes is ever executed (see DECISIONS.md). Scores are in [0, 1] and, for a
given answer and seed, always the same.
"""

from __future__ import annotations

import json
from bisect import bisect_left
from functools import lru_cache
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
    simulate: Callable[[Mapping[str, float], int], float]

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
        results = [self.simulate(answer, seed + offset) for offset in range(3)]
        return round(min(1.0, max(0.0, sum(results) / len(results))), 6)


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


@lru_cache(maxsize=6)
def _deals(seed):
    """Common random deals keep different strategies directly comparable."""
    rng = random.Random(seed)
    deals = []
    for index in range(30):
        skill = 0.2 + 0.7 * index / 29
        for _ in range(100):
            rounds = []
            for number in range(9):
                hand = [rng.randint(1, 13) for _ in range(3)]
                other = [rng.randint(1, 13) for _ in range(3)]
                card = max(hand) if rng.random() < skill else rng.choice(hand)
                def margin(value):
                    return int(card > value) - int(card < value)
                rounds.append((number in (2, 5, 8), rng.random(), margin(min(other)), margin(max(other))))
            deals.append((rounds, rng.random() < 0.5))
    return deals


@lru_cache(maxsize=48)
def _win_limits(seed, key_effort):
    # Choosing a stronger card can only reduce the player's lead. Cache the
    # highest effort that still wins each match, independent of the feedback rule.
    limits, serious = [], 0
    for rounds, wins_ties in _deals(seed):
        lead = 0 if wins_ties else -1
        changes = []
        for key, threshold, weak, strong in rounds:
            if key:
                serious += threshold < key_effort
                lead += 2 * (strong if threshold < key_effort else weak)
            else:
                lead += weak
                changes.append((threshold, strong - weak))
        limit = -1 if lead < 0 else 1
        if lead >= 0:
            for threshold, change in sorted(changes):
                lead += change
                if lead < 0:
                    limit = threshold
                    break
        limits.append(limit)
    return limits, serious


def _opponent(answer: Mapping[str, float], seed: int) -> float:
    limits, serious = _win_limits(seed, answer["key_round_effort"])
    window = int(answer["window"])
    base, gain = answer["base_effort"], answer["gain"]
    in_band = 0
    for start in range(0, 3000, 100):
        recent = deque()
        wins = count = 0
        for match, limit in enumerate(limits[start:start+100]):
            rate = count / len(recent) if recent else 0.5
            effort = min(1, max(0, base + gain * (rate - 0.5)))
            won = effort <= limit
            recent.append(won)
            count += won
            if len(recent) > window:
                count -= recent.popleft()
            if match >= 20:
                wins += won
        in_band += 32 <= wins <= 48
    return (in_band / 30) * min(1.0, serious / 8100)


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


@lru_cache(maxsize=6)
def _drop_draws(seed):
    rng = random.Random(seed)
    return sorted(rng.random() for _ in range(4000))


def _pity(answer: Mapping[str, float], seed: int) -> float:
    # Inverse CDF sampling, grouping identical pull counts.
    draws = _drop_draws(seed)
    drops, total, early, longest = len(draws), 0, 0, 0
    soft, hard = int(answer["soft_pity_start"]), int(answer["hard_pity"])
    survival, previous = 1.0, 0
    for pull in range(1, hard + 1):
        chance = answer["base_rate"] + answer["ramp"] * max(0, pull - soft + 1)
        survival *= max(0, 1 - chance)
        count = drops if pull == hard else bisect_left(draws, 1 - survival)
        total += pull * (count - previous)
        if pull <= 39:
            early = count
        if count == drops:
            longest = pull
            break
        previous = count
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

Halfway through, every fifth player gains 150 strength and the next player loses 150.
The score is the fraction of the oracle's improvement over coin-flip squared error,
clipped to 0..1, averaged over the first 600 matches, the next 900 and the last 1500
with weights 0.3, 0.3 and 0.4. The weighted gain is squared. Balance fast placement,
steady ratings and adapting to changing opponents."""


@lru_cache(maxsize=6)
def _matches(seed):
    rng = random.Random(seed)
    strength = [rng.gauss(1500, 200) for _ in range(60)]
    games = [0] * 60
    rows = []
    for i in range(3000):
        if i == 1500:
            for player in range(0, 60, 5):
                strength[player] += 150
                strength[player + 1] -= 150
        a, b = rng.sample(range(60), 2)
        truth = 1 / (1 + 10 ** ((strength[b] - strength[a]) / 400))
        result = float(rng.random() < truth)
        rows.append((a, b, games[a], games[b], result, (result - truth) ** 2))
        games[a] += 1
        games[b] += 1
    return rows


def _rating(answer: Mapping[str, float], seed: int) -> float:
    rows = _matches(seed)
    rating = [1500.0] * 60
    initial, final = answer["k_initial"], answer["k_final"]
    schedule = [final + (initial - final) * max(0, 1 - i / answer["settle_games"]) for i in range(501)]
    gain = 0.0
    for start, end, weight in ((0, 600, 0.3), (600, 1500, 0.3), (1500, 3000, 0.4)):
        ours = oracle = 0.0
        for a, b, na, nb, result, loss in rows[start:end]:
            error = result - 1 / (1 + 10 ** ((rating[b] - rating[a]) / 400))
            ours += error * error
            oracle += loss
            rating[a] += schedule[min(na, 500)] * error
            rating[b] -= schedule[min(nb, 500)] * error
        coin = 0.25 * (end - start)
        gain += weight * min(1.0, max(0.0, (coin - ours) / max(1e-9, coin - oracle)))
    return gain ** 2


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
