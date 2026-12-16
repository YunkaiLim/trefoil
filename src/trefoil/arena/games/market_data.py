"""The markets the two trading games are played on.

A *pool* is a panel of source companies on one calendar: daily price moves, turnover and a few
business figures each. The built-in pool is generated from the seed (no real prices are in this
repository); ``trefoil arena market build`` makes one from files the owner supplies.

A *market* is what one match sees: a dozen names over a stretch of that calendar. A name is
shown with its real company name, but the figures behind it may come from other companies'
rows, cut into stretches of random length and joined (D64). Which names are real, where the
joins are and which news is invented stays in the market object and never enters a view."""

from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

WARMUP = 60  # days of history a market has before its first trading day
MONTH = 21  # trading days
HORIZONS = (63, 126, 252, 504, 756, 1260)  # three months to five years
KINDS = ("real", "spliced", "mixed")
KIND_WEIGHTS = (25, 50, 25)
TEMPOS = {"months": (42, 126), "year": (200, 300), "years": (600, 900), "whole": (10**6, 10**6)}
NAMES = 12  # names in one market
SEAM_DAYS = 20  # days over which a join's change in swings is smoothed
POOL_VERSION = 1

# Ticker, company, line of business: public facts, used as labels only.
COMPANIES = (
    ("NVDA", "Nvidia", "chips"), ("TSM", "TSMC", "chips"), ("AMD", "AMD", "chips"), ("INTC", "Intel", "chips"),
    ("MSFT", "Microsoft", "software"), ("ORCL", "Oracle", "software"), ("CRM", "Salesforce", "software"),
    ("ADBE", "Adobe", "software"),
    ("XOM", "Exxon Mobil", "energy"), ("CVX", "Chevron", "energy"), ("SHEL", "Shell", "energy"), ("BP", "BP", "energy"),
    ("JPM", "JPMorgan Chase", "banks"), ("BAC", "Bank of America", "banks"), ("HSBC", "HSBC", "banks"),
    ("C", "Citigroup", "banks"),
    ("PFE", "Pfizer", "health"), ("JNJ", "Johnson & Johnson", "health"), ("MRK", "Merck", "health"),
    ("NVO", "Novo Nordisk", "health"),
    ("WMT", "Walmart", "retail"), ("COST", "Costco", "retail"), ("TGT", "Target", "retail"), ("HD", "Home Depot", "retail"),
)


@dataclass
class Source:
    """One company's rows on the pool's calendar. Every list has one entry per pool day; the
    price lists are ratios, so a stretch can be joined onto any price level."""

    ticker: str
    name: str
    sector: str
    first: int = 0  # first and last day it is listed
    last: int = 0
    end: str = ""  # what happens after ``last`` when that is before the pool's end: "failed" or "acquired"
    r: list[float] = field(default_factory=list)  # close / previous close
    g: list[float] = field(default_factory=list)  # open / previous close
    up: list[float] = field(default_factory=list)  # high / max(open, close)
    dn: list[float] = field(default_factory=list)  # low / min(open, close)
    turn: list[float] = field(default_factory=list)  # turnover against its own usual day (1 = usual)
    growth: list[float] = field(default_factory=list)  # yearly sales growth, as last published
    margin: list[float] = field(default_factory=list)  # profit margin, as last published
    ey: list[float] = field(default_factory=list)  # yearly earnings / price, as last published
    pub: list[int] = field(default_factory=list)  # the day those figures were published
    flow: list[float] = field(default_factory=list)  # institutions' net buying that day, -1..1
    crowd: list[float] = field(default_factory=list)  # how crowded the trade is, 0..100
    events: list[tuple[int, str, int, bool]] = field(default_factory=list)  # (day, kind, tone, true)


@dataclass
class Pool:
    edition: str
    days: int
    sources: list[Source]
    synthetic: bool = True


@dataclass
class Plan:
    """What a seed decides about its market before any data is touched."""

    seed: int
    edition: str
    kind: str
    tempo: str
    days: int


@dataclass
class Stock:
    """One name of a market. Lists run over the market's own days: index ``WARMUP + d`` is
    trading day ``d``."""

    ticker: str  # as shown
    name: str  # as shown
    company: str  # the real ticker the name belongs to
    slot: int
    size: float  # turnover of a usual day, in money
    o: list[float] = field(default_factory=list)
    h: list[float] = field(default_factory=list)
    l: list[float] = field(default_factory=list)  # noqa: E741 (open, high, low, close)
    c: list[float] = field(default_factory=list)
    turn: list[float] = field(default_factory=list)
    x: list[float] = field(default_factory=list)  # log return of the day
    sector: list[str] = field(default_factory=list)
    growth: list[float] = field(default_factory=list)
    margin: list[float] = field(default_factory=list)
    ey: list[float] = field(default_factory=list)
    pub: list[int] = field(default_factory=list)  # trading day the figures were published (can be negative)
    flow: list[float] = field(default_factory=list)
    crowd: list[float] = field(default_factory=list)
    last: int | None = None  # index of its last listed day, when it leaves the market
    end: str = ""
    segments: list[tuple[int, str]] = field(default_factory=list)  # (first index, source ticker)
    spliced: bool = False


@dataclass
class Market:
    plan: Plan
    stocks: list[Stock]
    index: list[float]
    sectors: dict[str, list[float]]
    news: dict[int, list[dict]]  # trading day the item is dated -> items; ``"_true"`` is stripped from views
    blind: bool = False
    synthetic: bool = True

    @property
    def days(self) -> int:
        return self.plan.days

    def by_ticker(self) -> dict[str, Stock]:
        return {stock.ticker: stock for stock in self.stocks}

    def listed(self, stock: Stock, index: int) -> bool:
        return stock.last is None or index <= stock.last


# --- the plan --------------------------------------------------------------------------


def plan(seed: int, edition: str, *, pool_days: int | None = None, days: int | None = None) -> Plan:
    """The kind, pace and length of a seed's market. ``days`` fixes the length (the banker's
    market has a set season); ``pool_days`` limits it to what a supplied pool can carry."""
    rng = random.Random(f"plan:{edition}:{seed}")
    kind = rng.choices(KINDS, KIND_WEIGHTS)[0]
    tempo = rng.choice(sorted(TEMPOS))
    fitting = [length for length in HORIZONS if pool_days is None or length + WARMUP <= pool_days]
    length = rng.choice(fitting or [HORIZONS[0]])
    if days is not None:
        length = days
    if pool_days is not None:
        length = min(length, pool_days - WARMUP)
    return Plan(seed, edition, kind, tempo, length)


# --- the built-in pool -------------------------------------------------------------------


def _clip(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value


def synthetic_pool(seed: int, edition: str, days: int) -> Pool:
    """A generated panel: one market mood, six lines of business that trend and turn, and for
    each company the things a trader can read (figures that move the price when published and
    for weeks after, institutions buying ahead of a rise, crowded run-ups that collapse, two
    companies that fail and one that is bought)."""
    rng = random.Random(f"pool:{edition}:{seed}")
    moods = {"bull": (0.0006, 0.008), "bear": (-0.0007, 0.013), "flat": (0.0001, 0.010)}
    mood = rng.choice(sorted(moods))
    market = []
    for _ in range(days):
        if rng.random() < 1 / 110:
            mood = rng.choice(sorted(moods))
        market.append(rng.gauss(*moods[mood]))
    sector_names = sorted({sector for _, _, sector in COMPANIES})
    sector_moves = {}
    for sector in sector_names:
        trend, moves = rng.uniform(-0.0006, 0.0008), []
        for _ in range(days):
            if rng.random() < 1 / 90:
                trend = rng.uniform(-0.0006, 0.0007)
            moves.append(trend + rng.gauss(0, 0.005))
        sector_moves[sector] = moves
    order = list(range(len(COMPANIES)))
    rng.shuffle(order)
    failing, bought = set(order[:2]), order[2]
    sources = []
    for number, (ticker, name, sector) in enumerate(COMPANIES):
        local = random.Random(f"pool:{edition}:{seed}:{ticker}")
        source = Source(ticker, name, sector, 0, days - 1)
        beta, sigma = local.uniform(0.7, 1.4), local.uniform(0.012, 0.026)
        growth, margin = local.uniform(-0.05, 0.25), local.uniform(0.02, 0.3)
        aim = growth + local.uniform(-0.1, 0.15)  # where the business is really heading
        ey = _clip(0.03 + 0.12 * margin + local.uniform(-0.01, 0.02), 0.002, 0.2)
        offset, published = local.randrange(63), -local.randrange(1, 60)
        drift_left, drift = 0, 0.0  # after a publication
        episode, episode_dir, tail = 0, 0, 0  # institutions building or cutting a holding
        pump, crash = 0, 0
        deal = 0
        fail_from = local.randrange(days // 4, max(days // 4 + 1, days * 3 // 4)) if number in failing else None
        fail_at = fail_from + local.randrange(120, 260) if fail_from is not None else None
        buy_at = local.randrange(days // 3, max(days // 3 + 1, days - 40)) if number == bought else None
        recent: list[float] = []
        for day in range(days):
            x = beta * market[day] + sector_moves[sector][day] + local.gauss(0, sigma)
            turn = math.exp(local.gauss(0, 0.25))
            flow = _clip(local.gauss(0, 0.2), -1, 1)
            heat = 0.0
            if fail_from is not None and day >= fail_from:
                aim, x = -0.35, x - 0.0025
                margin -= 0.002
                if day == fail_from + 20:
                    source.events.append((day, "warning", -1, True))
            if day % 63 == offset:  # a quarter's figures come out
                fresh = growth + 0.3 * (aim - growth) + local.gauss(0, 0.06)
                surprise = fresh - growth
                growth, published = fresh, day
                margin = _clip(margin + 0.2 * surprise + local.gauss(0, 0.01), -0.5, 0.6)
                ey = _clip(0.03 + 0.12 * margin + local.gauss(0, 0.006), -0.1, 0.2)
                x += 0.5 * surprise
                drift_left, drift = 20, 0.04 * surprise
                source.events.append((day, "earnings", 1 if surprise > 0 else -1, True))
            elif drift_left:
                x += drift
                drift *= 0.9
                drift_left -= 1
            if episode:
                x += episode_dir * 0.0018
                flow = _clip(episode_dir * local.uniform(0.4, 0.9) + local.gauss(0, 0.15), -1, 1)
                episode -= 1
                tail = 8 if not episode else 0
            elif tail:
                x += episode_dir * 0.001
                tail -= 1
            elif not pump and not crash and local.random() < 1 / 140:
                episode, episode_dir = local.randrange(15, 41), 1 if local.random() < 0.6 else -1
                if local.random() < 0.5 and day + 5 < days:
                    source.events.append((day + 5, "stake", episode_dir, True))
            if pump:
                x += local.uniform(0.025, 0.045)
                flow, heat, turn = -local.uniform(0.2, 0.6), local.uniform(38, 49), turn * 3
                pump -= 1
                crash = local.randrange(3, 6) if not pump else 0
            elif crash:
                x -= local.uniform(0.09, 0.14)
                turn *= 3
                crash -= 1
            elif fail_from is None and not episode and local.random() < 1 / 500:
                pump = local.randrange(6, 10)
                source.events.append((day, "deal", 1, False))  # good news that is not true
            if deal:
                x += 0.0025
                deal -= 1
            elif local.random() < 1 / 260:
                deal = 12
                source.events.append((day, "deal", 1, True))
            if buy_at is not None:
                if day == buy_at:
                    x += 0.22
                    source.events.append((day, "bid", 1, True))
                elif day > buy_at:
                    x = local.gauss(0, 0.001)
            recent.append(x)
            if len(recent) > 20:
                recent.pop(0)
            crowd = _clip(50 + 45 * math.tanh(3 * sum(recent)) + local.gauss(0, 6) + heat, 0, 100)
            source.r.append(math.exp(x))
            source.g.append(math.exp(0.35 * x + local.gauss(0, 0.003)))
            source.up.append(math.exp(abs(local.gauss(0, sigma * 0.45))))
            source.dn.append(math.exp(-abs(local.gauss(0, sigma * 0.45))))
            source.turn.append(turn * (1 + 8 * abs(x)))
            source.growth.append(round(growth, 4))
            source.margin.append(round(margin, 4))
            source.ey.append(round(ey, 4))
            source.pub.append(published)
            source.flow.append(round(flow, 3))
            source.crowd.append(round(crowd, 1))
        if fail_at is not None and fail_at < days - 1:
            source.last, source.end = fail_at, "failed"
        if buy_at is not None and buy_at + 30 < days - 1:
            source.last, source.end = buy_at + 30, "acquired"
        sources.append(source)
    return Pool(edition, days, sources, True)


# --- pools on disk -----------------------------------------------------------------------

_LISTS = ("r", "g", "up", "dn", "turn", "growth", "margin", "ey", "pub", "flow", "crowd")


def pool_document(pool: Pool) -> dict:
    return {
        "version": POOL_VERSION, "edition": pool.edition, "days": pool.days, "synthetic": pool.synthetic,
        "sources": [
            {"ticker": source.ticker, "name": source.name, "sector": source.sector, "first": source.first,
             "last": source.last, "end": source.end, "events": [list(event) for event in source.events],
             **{key: getattr(source, key) for key in _LISTS}}
            for source in pool.sources
        ],
    }


def pool_from_document(document: Any) -> Pool:
    """A pool read back from ``pool_document``. ValueError when the document is not one."""
    try:
        if document["version"] != POOL_VERSION:
            raise ValueError(f"pool version {document['version']} is not {POOL_VERSION}")
        days = int(document["days"])
        sources = []
        for item in document["sources"]:
            source = Source(str(item["ticker"]), str(item["name"]), str(item["sector"]), int(item["first"]),
                            int(item["last"]), str(item.get("end", "")))
            for key in _LISTS:
                values = list(item[key])
                if len(values) != days:
                    raise ValueError(f"{source.ticker}: {key} has {len(values)} days, not {days}")
                setattr(source, key, values)
            source.events = [(int(day), str(kind), int(tone), bool(true)) for day, kind, tone, true in item["events"]]
            sources.append(source)
        if len(sources) < 4 or days < WARMUP + HORIZONS[0]:
            raise ValueError(f"a pool needs at least 4 companies and {WARMUP + HORIZONS[0]} days")
        return Pool(str(document["edition"]), days, sources, bool(document.get("synthetic", False)))
    except (KeyError, TypeError) as exc:
        raise ValueError(f"not a market pool: {exc}") from exc


def load_pool(path: Path) -> Pool:
    try:
        return pool_from_document(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read the market pool {path}: {exc}") from exc


# --- one market --------------------------------------------------------------------------


def _free(taken: list[tuple[int, int]], start: int, stop: int) -> bool:
    return all(stop <= low or start >= high for low, high in taken)


def _swing(values: list[float]) -> float:
    if len(values) < 5:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))


def _stretches(rng: random.Random, tempo: str, span: int) -> list[tuple[int, int]]:
    """``(first index, one past the last)`` of a spliced name's stretches. The first one is
    already under way when the market's history begins, so joins do not line up."""
    low, high = TEMPOS[tempo]
    cuts, at = [], 0
    length = max(10, int(rng.randint(low, high) * rng.random())) if tempo != "whole" else span
    while at < span:
        stop = min(span, at + length)
        if span - stop < 10:  # no stub at the end
            stop = span
        cuts.append((at, stop))
        at, length = stop, rng.randint(low, high)
    return cuts


def assemble(pool: Pool, the_plan: Plan, *, blind: bool = False, names: int = NAMES) -> Market:
    """Build the market a plan describes from a pool. ``blind`` shows codes instead of company
    names and changes nothing else: the same seed gives the same figures either way."""
    rng = random.Random(f"market:{the_plan.edition}:{the_plan.seed}")
    span = WARMUP + the_plan.days
    if pool.days < span:
        raise ValueError(f"the pool has {pool.days} days; this market needs {span}")
    base = rng.randint(0, pool.days - span)  # the pool day of the market's first history day
    count = min(names, max(2, len(pool.sources) // 2))
    there = [index for index, source in enumerate(pool.sources)
             if source.first <= base and source.last >= base + WARMUP + 5]
    shown = sorted(rng.sample(there, min(count, len(there))), key=lambda index: pool.sources[index].ticker)
    if the_plan.kind == "real":
        real = set(shown)
    elif the_plan.kind == "spliced":
        real = set()
    else:
        real = {index for index in shown if rng.random() < 0.5}
        if len(real) == len(shown):
            real.discard(shown[0])
        if not real and len(shown) > 1:
            real.add(shown[-1])
    taken: dict[int, list[tuple[int, int]]] = {index: [(0, span)] for index in real}
    stocks = []
    for slot, own in enumerate(shown):
        company = pool.sources[own]
        ticker, name = (f"S{slot + 1:02d}", f"Company {slot + 1:02d}") if blind else (company.ticker, company.name)
        stock = Stock(ticker, name, company.ticker, slot, math.exp(rng.uniform(math.log(6e7), math.log(1.5e9))))
        price = rng.uniform(12, 380)
        pieces: list[tuple[int, int, int]] = []  # (first index, one past the last, source index)
        if own in real:
            pieces.append((0, span, own))
        else:
            for start, stop in _stretches(rng, the_plan.tempo, span):
                history = SEAM_DAYS if start else 0
                donors = [
                    index for index, source in enumerate(pool.sources)
                    if index != own and source.first <= base + start - history and source.last >= base + start + 5
                    and _free(taken.get(index, []), start, stop)
                ]
                if not donors:  # nothing free: the stretch before simply runs on
                    if pieces:
                        first, _, index = pieces[-1]
                        if _free([t for t in taken[index] if t != (first, start)], first, stop):
                            taken[index] = [t for t in taken[index] if t != (first, start)] + [(first, stop)]
                            pieces[-1] = (first, stop, index)
                            continue
                    donors = [own]  # a pool too small to splice from: the name keeps its own rows here
                index = rng.choice(donors)
                taken.setdefault(index, []).append((start, stop))
                pieces.append((start, stop, index))
            stock.spliced = any(index != own for _, _, index in pieces)
        closes_x: list[float] = []
        for start, stop, index in pieces:
            source = pool.sources[index]
            stock.segments.append((start, source.ticker))
            ratio = 1.0
            if start:  # smooth the change in how much the price swings
                before = _swing(closes_x[-SEAM_DAYS:])
                after = _swing([math.log(value) for value in source.r[base + start - SEAM_DAYS:base + start]])
                if before > 0 and after > 0:
                    ratio = _clip(before / after, 0.5, 2.0)
            for at in range(start, stop):
                day = base + at
                if day > source.last:
                    stock.last, stock.end = at - 1, source.end or "failed"
                    break
                power = 1 + (ratio - 1) * max(0.0, 1 - (at - start) / SEAM_DAYS)
                x = math.log(source.r[day]) * power
                opened = price * math.exp(math.log(source.g[day]) * power)
                closed = price * math.exp(x)
                stock.o.append(round(opened, 4))
                stock.c.append(round(closed, 4))
                stock.h.append(round(max(opened, closed) * source.up[day] ** power, 4))
                stock.l.append(round(min(opened, closed) * source.dn[day] ** power, 4))
                stock.turn.append(round(stock.size * source.turn[day]))
                stock.x.append(x)
                closes_x.append(x)
                stock.sector.append(source.sector)
                stock.growth.append(source.growth[day])
                stock.margin.append(source.margin[day])
                stock.ey.append(source.ey[day])
                stock.pub.append(source.pub[day] - base - WARMUP)
                stock.flow.append(source.flow[day])
                stock.crowd.append(source.crowd[day])
                price = closed
            if stock.last is not None:
                break
        stocks.append(stock)
    index, sectors = _indices(stocks, span)
    market = Market(the_plan, stocks, index, sectors, {}, blind, pool.synthetic)
    market.news = _stories(market, pool, base, rng)
    return market


def _indices(stocks: list[Stock], span: int) -> tuple[list[float], dict[str, list[float]]]:
    """The equal-weight index of the market's names, and one per line of business (a name
    counts toward the line its figures say it is in that day)."""
    labels = sorted({label for stock in stocks for label in stock.sector})
    level, levels = 1000.0, {label: 1000.0 for label in labels}
    index, sectors = [], {label: [] for label in labels}
    for at in range(span):
        moves = [(stock.sector[at], stock.x[at]) for stock in stocks if at < len(stock.x)]
        if moves:
            level *= math.exp(sum(x for _, x in moves) / len(moves))
        index.append(round(level, 2))
        for label in labels:
            mine = [x for sector, x in moves if sector == label]
            if mine:
                levels[label] *= math.exp(sum(mine) / len(mine))
            sectors[label].append(round(levels[label], 2))
    return index, sectors


# --- news ---------------------------------------------------------------------------------
#
# Every item is written here, at run time, from templates. None is a report about a real company
# or person: the firms, funds and offices named are invented, no person is named, and each item
# carries "synthetic": true wherever it is shown or stored (D66).

FIRMS = ("Halvorsen Grid", "Pellam Freight", "Quillon Stores", "Osterbrook Labs", "Marrowtide Systems", "Venn & Calder")
FUNDS = ("Greywater Fund", "Lantern Peak Capital", "Tollgate Pension Trust", "Northmere Partners")
OFFICES = ("the Harbor Markets Board", "the Meridian Trade Office")
PARTIES = ("A group of shareholders", "A former supplier", "A customer group", "A rival")
MATTERS = ("a supply contract", "its sales reporting", "a patent", "product safety", "its pension plan", "a lease")
TEXTS = {
    ("earnings", 1): ("{name} reports sales growth of {growth}, better than a quarter ago.",),
    ("earnings", -1): ("{name} reports sales growth of {growth}, worse than a quarter ago.",),
    ("deal", 1): ("{name} announces a supply agreement with {firm}.", "{name} says it has won a multi-year order from {firm}."),
    ("stake", 1): ("{fund} discloses a larger holding in {name}.",),
    ("stake", -1): ("{fund} discloses that it has cut its holding in {name}.",),
    ("warning", -1): ("{name} tells investors it may not be able to meet its debts over the coming year.",),
    ("bid", 1): ("{firm} agrees to buy {name} for cash.",),
    ("move", 1): ("{name} closed sharply higher on heavy trading.",),
    ("move", -1): ("{name} closed sharply lower on heavy trading.",),
    ("change", 0): ("{name} completes a reorganisation; most of its sales now come from {sector}.",
                    "{name} sets out a new business plan after a review by its board."),
    ("case", -1): ("{party} files a claim against {name} over {matter}.", "{office} opens an inquiry into {name} over {matter}."),
    ("case", 1): ("The claim against {name} over {matter} is dismissed.", "{name} settles the claim over {matter} without admitting fault."),
    ("denial", 0): ("{name} says an earlier report about it was wrong.",),
}


def _item(rng: random.Random, stock: Stock, day: int, kind: str, tone: int, true: bool, **more: str) -> dict:
    words = {"name": stock.name, "firm": rng.choice(FIRMS), "fund": rng.choice(FUNDS), "office": rng.choice(OFFICES),
             "party": rng.choice(PARTIES), "matter": rng.choice(MATTERS), "sector": "", "growth": "", **more}
    return {"day": day, "ticker": stock.ticker, "kind": kind, "tone": tone,
            "text": rng.choice(TEXTS[(kind, tone)]).format(**words), "synthetic": True, "_true": true}


def _stories(market: Market, pool: Pool, base: int, rng: random.Random) -> dict[int, list[dict]]:
    """News for every name, dated by trading day (shown the day after, like all data). What the
    rows themselves say happened is reported; a join gets a cover story, and so do some days
    with no join; claims and inquiries open and close; and some items are simply not true."""
    by_ticker = {source.ticker: source for source in pool.sources}
    news: dict[int, list[dict]] = {}

    def add(item: dict) -> None:
        if 0 <= item["day"] < market.days:
            news.setdefault(item["day"], []).append(item)

    for stock in market.stocks:
        length = len(stock.x)
        mine = random.Random(f"news:{market.plan.edition}:{market.plan.seed}:{stock.slot}")
        for number, (start, ticker) in enumerate(stock.segments):
            stop = stock.segments[number + 1][0] if number + 1 < len(stock.segments) else length
            if number and start < length:
                changed = stock.sector[start] != stock.sector[start - 1]
                add(_item(mine, stock, start - WARMUP, "change", 0, True, sector=stock.sector[start])
                    if changed else {**_item(mine, stock, start - WARMUP, "change", 0, True),
                                     "text": TEXTS[("change", 0)][1].format(name=stock.name)})
            for day, kind, tone, true in by_ticker[ticker].events:
                at = day - base
                if start <= at < min(stop, length):
                    growth = f"{stock.growth[at] * 100:.0f}%"
                    add(_item(mine, stock, at - WARMUP, kind, tone, true, growth=growth))
        swing = _swing(stock.x) or 0.02
        for at in range(WARMUP, length):
            day = at - WARMUP
            if abs(stock.x[at]) > 3 * swing:
                add(_item(mine, stock, day, "move", 1 if stock.x[at] > 0 else -1, True))
            roll = mine.random()
            if roll < 1 / 260:  # a cover story with nothing behind it, so a real one proves nothing
                add({**_item(mine, stock, day, "change", 0, False), "text": TEXTS[("change", 0)][1].format(name=stock.name)})
            elif roll < 1 / 260 + 1 / 300:  # a claim or an inquiry, and how it ends
                matter = mine.choice(MATTERS)
                add(_item(mine, stock, day, "case", -1, True, matter=matter))
                add(_item(mine, stock, day + mine.randrange(30, 90), "case", 1, True, matter=matter))
            elif roll < 1 / 260 + 1 / 300 + 1 / 120:  # something that is not true
                kind, tone = mine.choice((("deal", 1), ("stake", 1), ("stake", -1), ("case", -1)))
                add(_item(mine, stock, day, kind, tone, False))
                if mine.random() < 0.4:
                    add(_item(mine, stock, day + mine.randrange(3, 12), "denial", 0, True))
    for items in news.values():
        items.sort(key=lambda item: (item["ticker"], item["kind"]))
    return news


def shown_news(market: Market, day: int, limit: int = 10) -> list[dict]:
    """The items dated ``day``, as a view may carry them."""
    return [{key: value for key, value in item.items() if key != "_true"} for item in market.news.get(day, [])[:limit]]


__all__ = [
    "COMPANIES", "HORIZONS", "KINDS", "MONTH", "NAMES", "WARMUP", "Market", "Plan", "Pool", "Source", "Stock",
    "assemble", "load_pool", "plan", "pool_document", "pool_from_document", "shown_news", "synthetic_pool",
]
