"""Confidence intervals for mean scores, and the rule for calling a change real."""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass

RESAMPLES = 2000
TASK_COUNT = 3
MIN_EFFECT = 0.03
WIDTH_FLOOR = 0.03
_SEED = 12345  # the bootstrap is seeded so the same samples always give the same interval


@dataclass(frozen=True)
class Interval:
    n: int
    mean: float
    low: float
    high: float

    def describe(self) -> str:
        if self.n == 0:
            return "no samples"
        return f"{self.mean:.3f} [{self.low:.3f}, {self.high:.3f}] (n={self.n})"


def mean_interval(scores: Sequence[float], confidence: float = 0.95) -> Interval:
    """Mean with a percentile-bootstrap confidence interval. Scores live in [0, 1].

    With fewer than two samples nothing can be said about spread, so the interval is the whole range.
    """
    n = len(scores)
    if n == 0:
        return Interval(0, 0.0, 0.0, 1.0)
    mean = sum(scores) / n
    if n == 1:
        return Interval(1, mean, 0.0, 1.0)
    rng = random.Random(_SEED)
    means = sorted(sum(rng.choices(scores, k=n)) / n for _ in range(RESAMPLES))
    tail = (1 - confidence) / (2 * TASK_COUNT)  # Bonferroni across the task family
    low = means[int(tail * (RESAMPLES - 1))]
    high = means[int(round((1 - tail) * (RESAMPLES - 1)))]
    return Interval(n, mean, min(low, mean), max(high, mean))


REGRESSION = "regression"
IMPROVEMENT = "improvement"
NO_CHANGE = "no clear change"
TOO_FEW = "not enough samples"
NO_HISTORY = "no history yet"


def compare(current: Interval, baseline: Interval, min_samples: int) -> str:
    """A change counts only when both sides have enough samples and their intervals do not overlap."""
    if baseline.n == 0:
        return NO_HISTORY
    if current.n < min_samples or baseline.n < min_samples:
        return TOO_FEW
    if abs(current.mean - baseline.mean) < MIN_EFFECT:
        return NO_CHANGE
    # Impose a minimum uncertainty radius even on identical replies.
    def bounds(interval):
        return min(interval.low, interval.mean - WIDTH_FLOOR / 2), max(interval.high, interval.mean + WIDTH_FLOOR / 2)
    lo, hi = bounds(current)
    base_lo, base_hi = bounds(baseline)
    if base_lo - hi >= MIN_EFFECT:
        return REGRESSION
    if lo - base_hi >= MIN_EFFECT:
        return IMPROVEMENT
    return NO_CHANGE
