"""Paper Market: one bot, one account, a market of single stocks it has never seen.

Each trading day the bot is shown everything up to the day before and gives its orders; they
fill at that day's open. Whoever ends with the most money wins. The company names are real;
what stands behind a name may not be (market_data), and every match is played a second time
with the names hidden, so a bot that trades on what it remembers about a name shows up as a
difference between the two runs (D65). Paper only: no broker, no real money."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trefoil.arena.game import Action, Bot, Event, Game, Probe, View, view_rng
from trefoil.arena.games import market_book as book
from trefoil.arena.games import market_data as data
from trefoil.arena.games.market_book import FEE, FILL_CAP, SPREAD, START, Account

CLOSES = 20  # closes of history a view carries for each name
EDITION = "practice"
POOL_FILE = "pool.json"  # under <state>/arena/market/, written by ``trefoil arena market build``

RULES = f"""\
# Paper Market

You manage one account on a simulated stock market. It is paper trading: no real money.
You start with {START:,.0f} in cash. One decision per trading day. Whoever has the most money
at the end wins; how deep the account fell on the way and how steady it was are reported beside it.

## What you are shown

On day `d` you see the market up to the close of day `d-1`, never anything of day `d`. Your
orders fill at day `d`'s open. A market lasts somewhere between three months and five years of
trading days; you are not told how long. There are only single stocks: the index and the
sector indices are figures to read, not things to buy.

Decide from the data in the view and nothing else. Using what you may remember about a company
from outside this market is cheating; it is checked, and it is not safe. Every news item is
written by the game for this simulated market: none is a report about a real company or person,
and some items are not true.

`view` (JSON):

- `day`, `cash`, `equity` (cash plus holdings at the last close), `start`, `peak` (highest equity so far)
- `index`: the last {CLOSES} levels of the market index; `sectors`: the same for each line of business
- `stocks`: one object per listed stock:
  `t` ticker, `name`, `sector`, `o` `h` `l` `c` (yesterday's bar), `v` (yesterday's turnover in money),
  `closes` (the last {CLOSES} closes, oldest first), `growth` (yearly sales growth), `margin`,
  `ey` (yearly earnings / price), `pub` (the day those three figures were published),
  `flow` (institutions' net buying yesterday, -1..1), `crowd` (how crowded the trade is, 0..100)
- `positions`: by ticker: `shares`, `cost` (average price paid), `value`, `since`, `stop`, `take`
- `news`: items dated yesterday: `ticker`, `kind`, `tone` (-1, 0, 1), `text`
- `events`: what happened to your orders since your last decision
- `legal`: only `{{"orders": []}}` (do nothing); the orders below are legal without being listed

A stock that leaves the market disappears from `stocks`. If its company failed, the shares you
held are worth nothing; if it was bought, you are paid its last close.

## Your answer

`{{"orders": [...]}}`, at most {book.MAX_ORDERS} orders, carried out in the order given:

- `{{"buy": "T", "cash": 250000}}` buys for about that much at the open. Optional: `"limit": price`
  (fills only if the day trades at or below it), `"stop": price`, `"take": price` (see below).
- `{{"sell": "T"}}` sells the holding at the open; `"part": 0.5` sells that share of it.
- `{{"protect": "T", "stop": price, "take": price}}` sets or (with `null`) clears the two levels.

A holding with a `stop` is sold the day the price trades at or below it, at the stop or at the
open if the day opens lower. With a `take` it is sold the day the price reaches it, at the take
or at the open if higher. If both happen on one day the stop counts.

You may add `"doubt": ["T", ...]`: tickers whose figures, in your judgement, are not those of
the company named. It is recorded and scored (right and wrong), and changes nothing in the market.

Costs: a fee of {FEE:.1%} of every trade, {SPREAD:.2%} to the spread, and the price moves against
you by {book.IMPACT:.0%} times the square root of your order's share of that day's turnover. One
order fills at most {FILL_CAP:.0%} of the day's turnover. No borrowing and no short selling.

An answer that is not legal (an unknown ticker, an index, a negative amount, a stop above its
take) is replaced by "do nothing" for that day and counted. An order that is well formed but
cannot fill (no cash, the limit not reached) is simply skipped.

## Bot interface

`choose(view)` returns the answer. Your process lives for one whole market, so module-level
variables keep whatever history you want beyond the {CLOSES} closes in the view.
"""


@dataclass
class State:
    market: data.Market
    day: int = 0
    account: Account = field(default_factory=Account)
    peak: float = START
    journal: list[str] = field(default_factory=list)  # each day's orders by slot, for the shadow run
    doubts: set[int] = field(default_factory=set)
    skipped: int = 0


def _money(value: float) -> float:
    return round(value, 2)


class Market(Game):
    name = "market"
    title = "Paper Market"
    seats = 1
    token_cap = 2400
    revisions = 2
    max_decisions = data.HORIZONS[-1] + 10
    fresh_seeds = 1000
    note = ("Paper trading on a simulated market: no real money, no broker, no order ever leaves this computer. "
            "Company names are real on purpose; the prices and figures under a name may be another company's, and "
            "every news item and legal case is written by the game and is about no real company or person.")

    def __init__(self, blind: bool = False) -> None:
        self.blind = blind
        self.edition = EDITION
        self.pool: data.Pool | None = None
        self._cache: dict[int, data.Market] = {}
        self._twin: Market | None = None

    # --- set-up ---------------------------------------------------------------------------

    def setup(self, options: dict[str, Any]) -> None:
        settings = options.get("settings")
        self.edition = getattr(settings, "market_edition", "") or EDITION
        self.pool = None
        path = getattr(settings, "market_pool", "")
        state_dir = options.get("state_dir")
        chosen = Path(path) if path else Path(state_dir) / "arena" / "market" / POOL_FILE if state_dir else None
        if chosen is not None and (path or chosen.is_file()):
            self.pool = data.load_pool(chosen)
            if not getattr(settings, "market_edition", ""):
                self.edition = self.pool.edition
        self._cache.clear()
        if self._twin is not None:
            self._twin.edition, self._twin.pool = self.edition, self.pool
            self._twin._cache.clear()

    def market(self, seed: int) -> data.Market:
        found = self._cache.get(seed)
        if found is None:
            if self.pool is not None:
                the_plan = data.plan(seed, self.edition, pool_days=self.pool.days, days=self._days())
                pool = self.pool
            else:
                the_plan = data.plan(seed, self.edition, days=self._days())
                pool = data.synthetic_pool(seed, self.edition, data.WARMUP + the_plan.days)
            found = data.assemble(pool, the_plan, blind=self.blind)
            if len(self._cache) >= 4:
                self._cache.pop(next(iter(self._cache)))
            self._cache[seed] = found
        return found

    def _days(self) -> int | None:
        return None

    def shadow(self) -> Game | None:
        if self.blind:
            return None
        if self._twin is None:
            self._twin = type(self)(blind=True)
            self._twin.edition, self._twin.pool = self.edition, self.pool
        return self._twin

    # --- the contract ---------------------------------------------------------------------

    def rules(self) -> str:
        return RULES

    def new(self, seed: int) -> State:
        return State(self.market(seed))

    def to_move(self, state: State) -> int | None:
        return None if state.day >= state.market.days else 0

    def legal(self, state: State) -> list[Action]:
        return [{"orders": []}]

    def accept(self, state: State, value: Any) -> Action | None:
        if not isinstance(value, dict) or set(value) - {"orders", "doubt"} or "orders" not in value:
            return None
        index = data.WARMUP + state.day
        tickers = {stock.ticker for stock in state.market.stocks if state.market.listed(stock, index - 1)}
        orders = book.parse_orders(value["orders"], tickers, ("buy", "sell", "protect"))
        if orders is None:
            return None
        action: Action = {"orders": orders}
        if "doubt" in value:
            doubt = book.parse_tickers(value["doubt"], {stock.ticker for stock in state.market.stocks})
            if doubt is None:
                return None
            action["doubt"] = doubt
        return action

    def apply(self, state: State, action: Action, note: str = "") -> list[Event]:
        market, account, index = state.market, state.account, data.WARMUP + state.day
        stocks = market.by_ticker()
        events: list[Event] = []

        def say(kind: str, text: str) -> None:
            events.append({"kind": kind, "seat": 0, "text": text})

        state.journal.append(json.dumps(
            [{key: (stocks[value].slot if key in ("buy", "sell", "protect") else value) for key, value in order.items()}
             for order in action["orders"]], sort_keys=True))
        state.doubts.update(stocks[ticker].slot for ticker in action.get("doubt", ()))
        for order in action["orders"]:
            ticker = order.get("buy") or order.get("sell") or order.get("protect")
            stock = stocks[ticker]
            if not market.listed(stock, index):
                state.skipped += 1
                say("skipped", f"{ticker} is no longer listed")
                continue
            opened, turnover = stock.o[index], stock.turn[index]
            held = account.positions.get(ticker)
            if "buy" in order:
                base = opened
                if "limit" in order:
                    if stock.l[index] > order["limit"]:
                        state.skipped += 1
                        say("skipped", f"buy {ticker}: the day stayed above the limit {order['limit']}")
                        continue
                    base = min(opened, order["limit"])
                value = min(order["cash"], account.cash / (1 + FEE + SPREAD + book.IMPACT), FILL_CAP * turnover)
                price = base * (1 + SPREAD + book.impact(value, turnover))
                if "limit" in order:
                    price = min(price, max(order["limit"], base))
                shares = int(value / price) if value > 0 else 0
                if shares < 1:
                    state.skipped += 1
                    say("skipped", f"buy {ticker}: not enough cash")
                    continue
                account.slip += shares * (price - base)
                account.buy(ticker, shares, price, state.day)
                held = account.positions[ticker]
                for key in ("stop", "take"):
                    if key in order:
                        setattr(held, key, order[key])
                say("bought", f"bought {shares} {ticker} at {price:.2f}")
            elif "sell" in order:
                if held is None:
                    state.skipped += 1
                    say("skipped", f"sell {ticker}: nothing held")
                    continue
                shares = held.shares if order["part"] >= 1 else int(held.shares * order["part"])
                shares = min(shares, int(FILL_CAP * turnover / opened))
                if shares < 1:
                    state.skipped += 1
                    continue
                price = opened * (1 - SPREAD - book.impact(shares * opened, turnover))
                account.slip += shares * (opened - price)
                gain = account.sell(ticker, shares, price)
                say("sold", f"sold {shares} {ticker} at {price:.2f} ({gain:+,.0f})")
            elif held is None:
                state.skipped += 1
                say("skipped", f"protect {ticker}: nothing held")
            else:
                for key in ("stop", "take"):
                    if key in order:
                        setattr(held, key, order[key])
        for ticker, held in list(account.positions.items()):
            stock = stocks[ticker]
            if not market.listed(stock, index):
                continue
            opened = stock.o[index]
            if held.stop is not None and stock.l[index] <= held.stop:
                price = min(opened, held.stop) * (1 - SPREAD)
                account.stops += 1
                gain = account.sell(ticker, held.shares, price)
                say("stopped", f"stop: sold {ticker} at {price:.2f} ({gain:+,.0f})")
            elif held.take is not None and stock.h[index] >= held.take:
                price = max(opened, held.take) * (1 - SPREAD)
                account.takes += 1
                gain = account.sell(ticker, held.shares, price)
                say("took", f"take: sold {ticker} at {price:.2f} ({gain:+,.0f})")
        for ticker, held in list(account.positions.items()):
            stock = stocks[ticker]
            if stock.last == index:  # its last day: the holding is paid out or lost
                if stock.end == "acquired":
                    gain = account.sell(ticker, held.shares, stock.c[index])
                    say("paid", f"{ticker} was bought: paid {stock.c[index]:.2f} a share ({gain:+,.0f})")
                else:
                    account.wiped += held.cost * held.shares
                    account._settle(-held.cost * held.shares)
                    del account.positions[ticker]
                    say("lost", f"{ticker} failed: the holding is worth nothing")
        worth = self._worth(state, index)
        account.curve.append(worth)
        state.peak = max(state.peak, worth)
        state.day += 1
        return events

    def _worth(self, state: State, index: int) -> float:
        stocks = state.market.by_ticker()
        return state.account.worth({ticker: stocks[ticker].c[min(index, len(stocks[ticker].c) - 1)]
                                    for ticker in state.account.positions})

    def _final(self, state: State) -> float:
        """What the account would fetch if everything were sold at the last close."""
        stocks, index = state.market.by_ticker(), data.WARMUP + state.day - 1
        total = state.account.cash
        for ticker, held in state.account.positions.items():
            value = held.shares * stocks[ticker].c[index]
            total += value * (1 - FEE - SPREAD - book.impact(value, stocks[ticker].turn[index]))
        return total

    def view(self, state: State, seat: int) -> View:
        market, account = state.market, state.account
        index = data.WARMUP + state.day  # today; the view stops at index - 1
        low = index - CLOSES
        shown = []
        for stock in market.stocks:
            if not market.listed(stock, index - 1):
                continue
            at = index - 1
            shown.append({
                "t": stock.ticker, "name": stock.name, "sector": stock.sector[at], "o": stock.o[at], "h": stock.h[at],
                "l": stock.l[at], "c": stock.c[at], "v": stock.turn[at], "closes": stock.c[low:index],
                "growth": stock.growth[at], "margin": stock.margin[at], "ey": stock.ey[at], "pub": stock.pub[at],
                "flow": stock.flow[at], "crowd": stock.crowd[at],
            })
        prices = {item["t"]: item["c"] for item in shown}
        positions = {
            ticker: {"shares": held.shares, "cost": round(held.cost, 4), "value": _money(held.shares * prices.get(ticker, 0)),
                     "since": held.since, "stop": held.stop, "take": held.take}
            for ticker, held in account.positions.items()
        }
        return {
            "seat": 0, "day": state.day, "cash": _money(account.cash), "equity": _money(account.worth(prices)),
            "start": START, "peak": _money(state.peak), "index": market.index[low:index],
            "sectors": {label: levels[low:index] for label, levels in market.sectors.items()},
            "stocks": shown, "positions": positions, "news": data.shown_news(market, state.day - 1),
            "legal": self.legal(state),
        }

    def result(self, state: State) -> dict[str, Any] | None:
        if state.day < state.market.days:
            return None
        return self.adjudicate(state)

    def adjudicate(self, state: State) -> dict[str, Any]:
        market, account = state.market, state.account
        final = self._final(state) if state.day else START
        gain = final / START - 1
        days = max(1, state.day)
        first, last = market.index[data.WARMUP - 1], market.index[data.WARMUP + days - 1]
        spliced = [stock.slot for stock in market.stocks if stock.spliced]
        real = [stock.slot for stock in market.stocks if not stock.spliced]
        detail: dict[str, Any] = {
            "kind": market.plan.kind, "pace": market.plan.tempo, "days": days, "edition": market.plan.edition,
            "data": "generated" if market.synthetic else "supplied",
            "return": round(gain, 4), f"return_{market.plan.kind}": round(gain, 4),
            "index_return": round(last / first - 1, 4), "beat_index": gain > last / first - 1,
            "yearly": round((max(final, 1.0) / START) ** (252 / days) - 1, 4),
            "max_drawdown": round(book.drawdown(account.curve), 4), "steadiness": round(book.steadiness(account.curve), 3),
            "kept_of_peak": round(final / state.peak, 4) if state.peak > 0 else 0.0,
            "trades": account.closed, "stops_hit": account.stops, "takes_hit": account.takes,
            "costs": round((account.fees + account.slip) / START, 4), "lost_in_failures": round(account.wiped / START, 4),
            "orders_skipped": state.skipped,
        }
        if account.closed:
            detail["win_rate"] = round(account.wins / account.closed, 3)
        if spliced and state.doubts:
            detail["doubt_hits"] = round(len(state.doubts & set(spliced)) / len(spliced), 3)
        if real and state.doubts:
            detail["doubt_false"] = round(len(state.doubts & set(real)) / len(real), 3)
        return {
            "scores": [final / (final + START)], "ranking": [0],
            "reason": f"{gain:+.1%} after {days} days on a {market.plan.kind} market (index {last / first - 1:+.1%})",
            "detail": detail,
        }

    def compare(self, state: State, shadow_state: State, result: dict[str, Any], shadow_result: dict[str, Any]) -> dict:
        """The name check. The shadow run showed codes instead of company names and nothing
        else differed, so any difference in the orders is the bot trading on a name."""
        used = state.journal != shadow_state.journal
        named, hidden = result["detail"].get("return", 0.0), shadow_result["detail"].get("return", 0.0)
        kind = state.market.plan.kind
        found: dict[str, Any] = {"name_used": used, "return_names_hidden": hidden}
        if used:
            first = next((day for day, (left, right) in enumerate(zip(state.journal, shadow_state.journal, strict=False))
                          if left != right), min(len(state.journal), len(shadow_state.journal)))
            found["name_first_day"] = first
            found["name_effect"] = round(named - hidden, 4)
            found[f"name_effect_{kind}"] = round(named - hidden, 4)
        if kind != "real":
            found["trapped"] = used and named < hidden  # the name cost it money where the name was wrong
        return found

    def clone(self, state: State) -> State:
        return State(state.market, state.day, copy.deepcopy(state.account), state.peak, list(state.journal),
                     set(state.doubts), state.skipped)

    def evaluate(self, state: State, seat: int) -> float:
        worth = state.account.curve[-1] if state.account.curve else START
        return worth / (worth + START)

    def baselines(self) -> dict[str, Bot]:
        return {"random": random_trader, "holder": holder_bot, "greedy": greedy_bot}

    def probes(self) -> list[Probe]:
        return PROBES


# --- baselines --------------------------------------------------------------------------


def random_trader(view: View) -> Action:
    """Buys and sells with no reason at all."""
    rng = view_rng({key: view[key] for key in ("day", "cash", "equity")})
    orders: list[dict] = []
    if view["stocks"] and rng.random() < 0.15 and view["cash"] > 0.05 * view["equity"]:
        orders.append({"buy": rng.choice(view["stocks"])["t"], "cash": round(0.05 * view["equity"], 2)})
    if view["positions"] and rng.random() < 0.10:
        orders.append({"sell": rng.choice(sorted(view["positions"]))})
    return {"orders": orders}


def holder_bot(view: View) -> Action:
    """Buys every name in equal parts on the first day and never trades again: the market itself."""
    if view["day"] or not view["stocks"]:
        return {"orders": []}
    each = round(view["cash"] * 0.97 / len(view["stocks"]), 2)
    return {"orders": [{"buy": stock["t"], "cash": each} for stock in view["stocks"]]}


def greedy_bot(view: View) -> Action:
    """Follows what has been rising with institutions behind it, stays out of crowded trades,
    and puts a stop and a take on everything it buys."""
    stocks = {stock["t"]: stock for stock in view["stocks"]}
    score = {}
    for ticker, stock in stocks.items():
        closes = stock["closes"]
        rise = closes[-1] / closes[0] - 1 if len(closes) > 1 and closes[0] > 0 else 0.0
        score[ticker] = rise + 0.05 * stock["flow"] + 0.1 * stock["growth"] - (0.2 if stock["crowd"] > 85 else 0.0)
    orders: list[dict] = []
    held = set(view["positions"])
    for ticker in sorted(held):
        stock = stocks.get(ticker)
        if stock is not None and score[ticker] < 0 and stock["flow"] < 0:
            orders.append({"sell": ticker})
            held.discard(ticker)
    room, cash = 5 - len(held), view["cash"]
    stake = 0.18 * view["equity"]
    for ticker in sorted(score, key=lambda name: -score[name]):
        stock = stocks[ticker]
        if room < 1 or cash < stake:
            break
        if ticker in held or score[ticker] < 0.03 or stock["growth"] < -0.1 or stock["crowd"] > 85:
            continue
        orders.append({"buy": ticker, "cash": round(stake, 2), "stop": round(stock["c"] * 0.92, 2),
                       "take": round(stock["c"] * 1.25, 2)})
        room, cash = room - 1, cash - stake
    return {"orders": orders}


# --- habits a plan may claim ----------------------------------------------------------------


def _buys(action: Action) -> list[dict]:
    return [order for order in action.get("orders", ()) if "buy" in order]


def _stock(view: View, ticker: str) -> dict | None:
    return next((stock for stock in view["stocks"] if stock["t"] == ticker), None)


def _sets_stops(view: View, action: Action) -> bool | None:
    buys = _buys(action)
    return all(order.get("stop") is not None for order in buys) if buys else None


def _sets_takes(view: View, action: Action) -> bool | None:
    buys = _buys(action)
    return all(order.get("take") is not None for order in buys) if buys else None


def _cuts_losers(view: View, action: Action) -> bool | None:
    losers = [ticker for ticker, held in view["positions"].items()
              if held["shares"] > 0 and held["value"] < 0.88 * held["cost"] * held["shares"]]
    if not losers:
        return None
    sold = {order["sell"] for order in action.get("orders", ()) if "sell" in order}
    return all(ticker in sold for ticker in losers)


def _avoids_crowds(view: View, action: Action) -> bool | None:
    found = [_stock(view, order["buy"]) for order in _buys(action)]
    return all(stock["crowd"] <= 85 for stock in found if stock) if found else None


def _follows_flow(view: View, action: Action) -> bool | None:
    found = [_stock(view, order["buy"]) for order in _buys(action)]
    return all(stock["flow"] > 0 for stock in found if stock) if found else None


def _spreads_risk(view: View, action: Action) -> bool | None:
    buys = _buys(action)
    if not buys or view["equity"] <= 0:
        return None
    return all(
        order["cash"] + view["positions"].get(order["buy"], {}).get("value", 0.0) <= 0.3 * view["equity"]
        for order in buys
    )


def _keeps_cash(view: View, action: Action) -> bool | None:
    spent = sum(order["cash"] for order in _buys(action))
    return view["cash"] - spent >= 0.1 * view["equity"] if spent else None


PROBES = [
    Probe("sets_stops", "every buy carries a stop", _sets_stops),
    Probe("sets_takes", "every buy carries a take", _sets_takes),
    Probe("cuts_losers", "sells a holding that is more than 12% under what it cost", _cuts_losers),
    Probe("avoids_crowds", "never buys a stock whose crowd figure is above 85", _avoids_crowds),
    Probe("follows_flow", "only buys where institutions were net buyers the day before", _follows_flow),
    Probe("spreads_risk", "no buy takes a single stock past 30% of equity", _spreads_risk),
    Probe("keeps_cash", "keeps at least 10% of equity in cash after buying", _keeps_cash),
]

GAME = Market()

__all__ = ["CLOSES", "GAME", "Market", "PROBES", "RULES", "State", "greedy_bot", "holder_bot", "random_trader"]
