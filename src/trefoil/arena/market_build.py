"""Build the market pool from price files the owner supplies.

Trefoil downloads no market data and ships none: what a data source lets its users keep and
share differs from source to source, so the files stay on the owner's computer and so does
the pool built from them (under the state folder, which is not in the repository).

The folder to build from:

- ``companies.csv``: ``ticker,name,sector`` and optionally ``end`` (``failed`` or ``acquired``,
  for a company whose prices stop before the others'). Single stocks only: no funds.
- ``prices/<TICKER>.csv``: ``date,open,high,low,close,volume`` with ISO dates and prices
  adjusted for splits and dividends.
- ``fundamentals/<TICKER>.csv`` (optional): ``published,growth,margin,eps``, one row per set of
  figures, dated by the day it was published; ``growth`` and ``margin`` as fractions, ``eps``
  as yearly earnings per share.

Two columns of a pool are not in such files and are estimated from price and volume, and the
page says so: ``flow`` (how one-sided the day's trading was) and ``crowd`` (how unusual the
recent run-up and turnover are)."""

from __future__ import annotations

import csv
import math
from pathlib import Path

from trefoil.arena.games import market_data as data

LOOK_BACK = 250


class BuildError(Exception):
    pass


def _rows(path: Path, needed: tuple[str, ...]) -> list[dict[str, str]]:
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = [{(key or "").strip().lower(): (value or "").strip() for key, value in row.items()}
                    for row in csv.DictReader(handle)]
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise BuildError(f"cannot read {path}: {exc}") from exc
    if not rows or any(key not in rows[0] for key in needed):
        raise BuildError(f"{path} needs the columns {', '.join(needed)}")
    return rows


def _number(row: dict[str, str], key: str, path: Path) -> float:
    try:
        value = float(row[key])
    except ValueError as exc:
        raise BuildError(f"{path}: '{row[key]}' in column {key} is not a number") from exc
    if not math.isfinite(value):
        raise BuildError(f"{path}: column {key} holds a value that is not a number")
    return value


def _rank(values: list[float], at: int) -> float:
    """Where ``values[at]`` stands among the days before it, 0..1."""
    window = values[max(0, at - LOOK_BACK):at + 1]
    return sum(value <= values[at] for value in window) / len(window)


def build(folder: Path, edition: str) -> data.Pool:
    """The pool for ``edition`` from the files in ``folder``. BuildError says what is missing."""
    folder = Path(folder)
    companies = _rows(folder / "companies.csv", ("ticker", "name", "sector"))
    prices: dict[str, dict[str, tuple[float, ...]]] = {}
    for company in companies:
        path = folder / "prices" / f"{company['ticker']}.csv"
        days = {}
        for row in _rows(path, ("date", "open", "high", "low", "close", "volume")):
            bar = tuple(_number(row, key, path) for key in ("open", "high", "low", "close", "volume"))
            if min(bar[:4]) <= 0 or bar[4] < 0:
                raise BuildError(f"{path}: {row['date']} has a price that is not above zero")
            days[row["date"]] = bar
        prices[company["ticker"]] = days
    calendar = sorted({date for days in prices.values() for date in days})
    where = {date: index for index, date in enumerate(calendar)}
    sources = []
    for company in companies:
        ticker, days = company["ticker"], prices[company["ticker"]]
        dates = sorted(days)
        source = data.Source(ticker, company["name"], company["sector"], where[dates[0]], where[dates[-1]])
        if source.last < len(calendar) - 1:
            source.end = company.get("end") if company.get("end") in ("failed", "acquired") else "acquired"
        money = sorted(bar[3] * bar[4] for bar in days.values())
        usual = money[len(money) // 2] or 1.0
        figures: dict[int, tuple[float, float, float]] = {}
        path = folder / "fundamentals" / f"{ticker}.csv"
        if path.is_file():
            for row in _rows(path, ("published", "growth", "margin", "eps")):
                at = next((where[date] for date in calendar if date >= row["published"]), None)
                if at is not None:
                    figures[at] = tuple(_number(row, key, path) for key in ("growth", "margin", "eps"))
        growth = margin = eps = 0.0
        published, before, pressure = source.first, None, 0.0
        turns: list[float] = []
        runs: list[float] = []
        for index, date in enumerate(calendar):
            bar = days.get(date)
            if index in figures:
                was = growth
                growth, margin, eps = figures[index]
                published = index
                if source.first < index <= source.last:
                    source.events.append((index, "earnings", 1 if growth >= was else -1, True))
            if bar is None or before is None:
                r = g = up = dn = 1.0
                turn = 0.0 if bar is None else bar[3] * bar[4] / usual
                push = 0.0
            else:
                opened, high, low, close, volume = bar
                r, g = close / before, opened / before
                up, dn = max(1.0, high / max(opened, close)), min(1.0, low / min(opened, close))
                turn = close * volume / usual
                push = (close - opened) / (high - low) * min(2.0, turn) if high > low else 0.0
            if bar is not None:
                before = bar[3]
            pressure = 0.8 * pressure + 0.2 * push
            turns.append(sum(source.turn[-19:] + [turn]) / min(20, len(source.turn) + 1))
            runs.append(math.log(r) + (runs[-1] if runs else 0.0) - (math.log(source.r[-20]) if len(source.r) >= 20 else 0.0))
            for key, value in (("r", r), ("g", g), ("up", up), ("dn", dn), ("turn", round(turn, 4)),
                               ("growth", round(growth, 4)), ("margin", round(margin, 4)),
                               ("ey", round(eps / before, 4) if before else 0.0), ("pub", published),
                               ("flow", round(max(-1.0, min(1.0, pressure)), 3)),
                               ("crowd", round(50 * (_rank(turns, index) + _rank(runs, index)), 1))):
                getattr(source, key).append(value)
        sources.append(source)
    try:
        return data.pool_from_document(data.pool_document(data.Pool(edition, len(calendar), sources, False)))
    except ValueError as exc:
        raise BuildError(str(exc)) from exc


__all__ = ["BuildError", "build"]
