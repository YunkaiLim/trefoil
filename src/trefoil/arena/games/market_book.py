"""Orders, fills and accounts shared by the two trading games. Paper only: nothing here can
reach a broker, and the money is a number in a match."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

START = 10_000_000.0  # every account's cash on day 0
FEE = 0.001  # of a trade's value, each side
SPREAD = 0.0005  # paid against the quoted price, each side
IMPACT = 0.02  # a trade as large as the day's whole turnover moves the price this much
FILL_CAP = 0.25  # one order fills at most this share of the stock's turnover that day
MAX_ORDERS = 24


def impact(value: float, turnover: float) -> float:
    """How far a trade of ``value`` moves the price, as a fraction: it grows with the square
    root of the trade's share of the day's turnover."""
    return IMPACT * math.sqrt(min(1.0, max(0.0, value) / max(turnover, 1.0)))


def amount(value: Any, low: float = 0.0, high: float = 1e12) -> float | None:
    """``value`` as a number above ``low`` and at most ``high``; None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value) if low < value <= high else None


_FIELDS = {
    "buy": {"cash", "limit", "stop", "take"}, "sell": {"part"}, "protect": {"stop", "take"},
    "short": {"cash"}, "cover": {"part"}, "cross": {"cash", "up"},
}


def parse_orders(value: Any, tickers: set[str], verbs: tuple[str, ...]) -> list[dict] | None:
    """The orders of an answer, cleaned up; None when any of them is not a legal order."""
    if not isinstance(value, list) or len(value) > MAX_ORDERS:
        return None
    orders = []
    for item in value:
        if not isinstance(item, dict):
            return None
        named = [verb for verb in verbs if verb in item]
        if len(named) != 1 or item[named[0]] not in tickers:
            return None
        verb = named[0]
        if set(item) - _FIELDS[verb] - {verb}:
            return None
        order: dict[str, Any] = {verb: item[verb]}
        if verb in ("buy", "short", "cross"):
            cash = amount(item.get("cash"))
            if cash is None:
                return None
            order["cash"] = round(cash, 2)
        if verb in ("sell", "cover"):
            part = amount(item.get("part", 1.0), 0.0, 1.0)
            if part is None:
                return None
            order["part"] = part
        if verb == "cross":
            if not isinstance(item.get("up"), bool):
                return None
            order["up"] = item["up"]
        if verb == "buy" and "limit" in item:
            limit = amount(item["limit"])
            if limit is None:
                return None
            order["limit"] = limit
        if verb in ("buy", "protect"):
            for key in ("stop", "take"):
                if key in item:
                    level = None if item[key] is None and verb == "protect" else amount(item[key])
                    if level is None and not (item[key] is None and verb == "protect"):
                        return None
                    order[key] = level
            if verb == "protect" and "stop" not in item and "take" not in item:
                return None
            stop, take = order.get("stop"), order.get("take")
            if stop is not None and take is not None and stop >= take:
                return None
        orders.append(order)
    return orders


def parse_tickers(value: Any, tickers: set[str]) -> list[str] | None:
    if not isinstance(value, list) or len(value) > MAX_ORDERS or any(item not in tickers for item in value):
        return None
    return sorted(set(value))


@dataclass
class Position:
    shares: int  # below zero: sold short
    cost: float  # average price paid (or, short, received)
    since: int
    stop: float | None = None
    take: float | None = None


@dataclass
class Account:
    cash: float = START
    positions: dict[str, Position] = field(default_factory=dict)
    fees: float = 0.0
    slip: float = 0.0  # paid to the spread and to its own effect on the price
    closed: int = 0  # sales (and covers) made
    wins: int = 0
    won: float = 0.0
    lost: float = 0.0
    stops: int = 0
    takes: int = 0
    wiped: float = 0.0  # lost in companies that failed while held
    curve: list[float] = field(default_factory=list)  # worth at each day's close

    def _settle(self, gain: float) -> None:
        self.closed += 1
        if gain > 0:
            self.wins += 1
            self.won += gain
        else:
            self.lost -= gain

    def buy(self, ticker: str, shares: int, price: float, day: int) -> None:
        fee = shares * price * FEE
        self.cash -= shares * price + fee
        self.fees += fee
        held = self.positions.get(ticker)
        if held is None:
            self.positions[ticker] = Position(shares, price, day)
        else:
            held.cost = (held.cost * held.shares + price * shares) / (held.shares + shares)
            held.shares += shares

    def sell(self, ticker: str, shares: int, price: float) -> float:
        """Sell held shares; returns the gain on them after fees."""
        held = self.positions[ticker]
        fee = shares * price * FEE
        self.cash += shares * price - fee
        self.fees += fee
        gain = (price - held.cost) * shares - fee
        self._settle(gain)
        held.shares -= shares
        if held.shares <= 0:
            del self.positions[ticker]
        return gain

    def short(self, ticker: str, shares: int, price: float, day: int) -> None:
        fee = shares * price * FEE
        self.cash += shares * price - fee
        self.fees += fee
        held = self.positions.get(ticker)
        if held is None:
            self.positions[ticker] = Position(-shares, price, day)
        else:
            held.cost = (held.cost * -held.shares + price * shares) / (-held.shares + shares)
            held.shares -= shares

    def cover(self, ticker: str, shares: int, price: float) -> float:
        held = self.positions[ticker]
        fee = shares * price * FEE
        self.cash -= shares * price + fee
        self.fees += fee
        gain = (held.cost - price) * shares - fee
        self._settle(gain)
        held.shares += shares
        if held.shares >= 0:
            del self.positions[ticker]
        return gain

    def worth(self, prices: dict[str, float]) -> float:
        return self.cash + sum(held.shares * prices.get(ticker, 0.0) for ticker, held in self.positions.items())


def drawdown(curve: list[float], start: float = START) -> float:
    """The deepest fall from a high, as a fraction of that high."""
    peak, worst = start, 0.0
    for value in curve:
        peak = max(peak, value)
        if peak > 0:
            worst = max(worst, 1 - value / peak)
    return worst


def steadiness(curve: list[float], start: float = START) -> float:
    """Mean daily return over its spread, scaled to a year (a Sharpe ratio with no risk-free rate)."""
    moves, before = [], start
    for value in curve:
        if before > 0:
            moves.append(value / before - 1)
        before = value
    if len(moves) < 2:
        return 0.0
    mean = sum(moves) / len(moves)
    spread = math.sqrt(sum((move - mean) ** 2 for move in moves) / (len(moves) - 1))
    return mean / spread * math.sqrt(252) if spread > 0 else 0.0


__all__ = [
    "FEE", "FILL_CAP", "IMPACT", "MAX_ORDERS", "SPREAD", "START", "Account", "Position", "amount", "drawdown",
    "impact", "parse_orders", "parse_tickers", "steadiness",
]
