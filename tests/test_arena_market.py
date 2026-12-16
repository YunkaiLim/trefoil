"""The paper market: spliced histories under real names, yesterday's data only, the name
check, the order book and the pool builder. All offline, on generated practice markets."""

import collections
import json

import pytest

from trefoil.arena import games, market_build, referee
from trefoil.arena.games import market_book as book
from trefoil.arena.games import market_data as data
from trefoil.arena.players import FunctionPlayer

SPLICED, REAL, MIXED = 7, 13, 33  # practice seeds with 63-day markets of each kind


@pytest.fixture
def game():
    found = games.get("market")
    found.setup({})
    return found


def quiet(view):
    return {"orders": []}


def run(game, bot, seed):
    return referee.play(game, [FunctionPlayer("x", bot)], seed)


# --- what a market is made of -----------------------------------------------------------------


def test_a_seed_decides_kind_pace_and_length_and_all_three_kinds_come_up():
    plans = [data.plan(seed, "practice") for seed in range(1, 201)]
    kinds = collections.Counter(plan.kind for plan in plans)
    assert set(kinds) == set(data.KINDS) and kinds["spliced"] > kinds["real"] > 0 and kinds["mixed"] > 0
    assert {plan.days for plan in plans} == set(data.HORIZONS)  # three months to five years
    assert len({plan.tempo for plan in plans}) == len(data.TEMPOS)
    assert data.plan(7, "practice") == data.plan(7, "practice") != data.plan(7, "2027-01")  # a new edition, new markets
    assert data.plan(1, "practice", pool_days=200).days <= 200 - data.WARMUP


def test_real_names_sit_on_other_companies_rows_only_where_the_kind_says(game):
    real, spliced, mixed = (game.market(seed) for seed in (REAL, SPLICED, MIXED))
    names = {ticker: name for ticker, name, _ in data.COMPANIES}
    for market in (real, spliced, mixed):
        assert len(market.stocks) == data.NAMES and all(names[stock.ticker] == stock.name for stock in market.stocks)
    assert not any(stock.spliced for stock in real.stocks)
    assert all(segments == [(0, stock.ticker)] for stock in real.stocks for segments in [stock.segments])
    assert all(stock.spliced for stock in spliced.stocks)
    assert 0 < sum(stock.spliced for stock in mixed.stocks) < data.NAMES
    for stock in spliced.stocks:
        assert any(source != stock.ticker for _, source in stock.segments)  # somebody else's history
        assert all(low > 0 and low <= min(opened, close) and high >= max(opened, close)
                   for opened, high, low, close in zip(stock.o, stock.h, stock.l, stock.c, strict=True))


def test_a_join_does_not_show_as_a_jump_in_the_price(game):
    market = game.market(11)  # spliced, joins about once a year
    for stock in market.stocks:
        ordinary = sorted(abs(value) for value in stock.x[1:])[int(0.99 * (len(stock.x) - 1))]
        for first, _ in stock.segments[1:]:
            assert abs(stock.x[first]) <= max(0.12, 3 * ordinary)


def test_the_blind_twin_is_the_same_market_with_the_names_taken_off(game):
    market, twin = game.market(SPLICED), game.shadow().market(SPLICED)
    assert game.shadow().shadow() is None
    for stock, hidden in zip(market.stocks, twin.stocks, strict=True):
        assert (stock.c, stock.turn, stock.growth, stock.flow) == (hidden.c, hidden.turn, hidden.growth, hidden.flow)
        assert hidden.ticker.startswith("S") and hidden.name.startswith("Company") and hidden.slot == stock.slot
    assert sum(len(items) for items in market.news.values()) == sum(len(items) for items in twin.news.values())
    assert not any(stock.name in item["text"] for items in twin.news.values() for item in items
                   for stock in market.stocks)


def test_every_news_item_is_marked_as_written_by_the_game_and_names_no_person(game):
    market = game.market(MIXED)
    items = [item for day in market.news.values() for item in day]
    assert len(items) > 10 and all(item["synthetic"] is True for item in items)
    assert {(item["kind"], item["tone"]) for item in items} <= set(data.TEXTS) and any(not item["_true"] for item in items)
    state = game.new(MIXED)
    for _ in range(40):
        view = game.view(state, 0)
        assert all("_true" not in item and item["day"] == state.day - 1 for item in view["news"])
        game.apply(state, {"orders": []})
    for texts in data.TEXTS.values():
        assert not any(word in str(texts) for word in ("CEO", "chief executive", "arrest", "fraud", "prison"))


# --- only yesterday ---------------------------------------------------------------------------


def test_a_view_ends_yesterday_and_an_order_fills_at_todays_open(game):
    state = game.new(SPLICED)
    market = state.market
    for _ in range(5):
        game.apply(state, {"orders": []})
    view, at = game.view(state, 0), data.WARMUP + state.day
    stocks = market.by_ticker()
    for shown in view["stocks"]:
        stock = stocks[shown["t"]]
        assert shown["c"] == stock.c[at - 1] and shown["closes"][-1] == stock.c[at - 1]
        assert len(shown["closes"]) <= at and shown["pub"] < state.day  # figures by the day they were published
    assert view["index"][-1] == market.index[at - 1]
    ticker = view["stocks"][0]["t"]
    events = game.apply(state, game.accept(state, {"orders": [{"buy": ticker, "cash": 500_000}]}))
    paid = state.account.positions[ticker].cost
    assert events[0]["kind"] == "bought" and paid > stocks[ticker].o[at] and paid < stocks[ticker].o[at] * 1.01
    assert state.account.fees > 0 and state.account.slip > 0


def test_only_single_listed_stocks_can_be_ordered_and_a_malformed_order_is_no_answer(game):
    state = game.new(SPLICED)
    ticker = state.market.stocks[0].ticker
    good = [{"buy": ticker, "cash": 1000, "stop": 1.0, "take": 9999.0}, {"sell": ticker, "part": 0.5},
            {"protect": ticker, "stop": None}]
    assert game.accept(state, {"orders": good, "doubt": [ticker]}) is not None
    for bad in ({"orders": [{"buy": "SPY", "cash": 1000}]}, {"orders": [{"buy": ticker}]}, {"orders": "all in"},
                {"orders": [{"buy": ticker, "cash": -5}]}, {"orders": [{"buy": ticker, "cash": 5, "stop": 9, "take": 3}]},
                {"orders": [{"short": ticker, "cash": 1000}]}, {"orders": [], "leverage": 3}, 0, None,
                {"orders": [{"buy": ticker, "cash": 1}] * (book.MAX_ORDERS + 1)}, {"orders": [], "doubt": ["SPY"]}):
        assert game.accept(state, bad) is None, bad


def test_stops_takes_and_a_company_that_fails_or_is_bought(game):
    state = game.new(REAL)
    leaver = next(stock for stock in state.market.stocks if stock.last is not None)
    other = next(stock for stock in state.market.stocks if stock.last is None)
    game.apply(state, game.accept(state, {"orders": [
        {"buy": leaver.ticker, "cash": 400_000}, {"buy": other.ticker, "cash": 400_000, "stop": other.c[data.WARMUP] * 2}]}))
    assert other.ticker not in state.account.positions and state.account.stops == 1  # the stop was above the price
    while state.day <= leaver.last - data.WARMUP:
        game.apply(state, {"orders": []})
    assert leaver.ticker not in state.account.positions
    game.apply(state, {"orders": []})
    assert leaver.ticker not in [shown["t"] for shown in game.view(state, 0)["stocks"]]
    if leaver.end == "failed":
        assert state.account.wiped > 0
    else:
        assert state.account.wiped == 0 and state.account.cash > book.START - 800_000


def test_the_three_baselines_play_every_kind_without_one_illegal_answer(game):
    for seed in (SPLICED, REAL, MIXED):
        for name, bot in game.baselines().items():
            outcome = run(game, bot, seed)
            detail = outcome["detail"]
            assert outcome["seats"][0]["illegal"] == 0 and outcome["seats"][0]["fallbacks"] == 0, name
            assert detail["kind"] == data.plan(seed, "practice").kind and detail["data"] == "generated"
            assert f"return_{detail['kind']}" in detail and 0 < outcome["scores"][0] < 1
            assert detail["name_used"] is False, name  # no false alarm
    assert run(game, quiet, SPLICED)["scores"] == [0.5]  # cash is kept whole
    assert run(game, game.baselines()["holder"], SPLICED)["detail"]["max_drawdown"] > 0


# --- the name check ---------------------------------------------------------------------------


def fan(view):
    """Buys the famous chip maker because of its name and nothing else."""
    if view["day"] != 2:
        return {"orders": []}
    return {"orders": [{"buy": stock["t"], "cash": 2_000_000} for stock in view["stocks"]
                       if stock["name"] in ("Nvidia", "TSMC", "AMD", "Microsoft", "Costco", "Adobe")]}


def test_a_bot_that_trades_on_a_company_name_is_caught_and_one_that_does_not_is_not(game):
    caught = run(game, fan, SPLICED)["detail"]
    assert caught["name_used"] is True and caught["name_first_day"] == 2
    assert caught["name_effect"] == pytest.approx(caught["return"] - caught["return_names_hidden"], abs=1e-4)
    assert isinstance(caught["trapped"], bool) and caught["trapped"] == (caught["name_effect"] < 0)
    assert "name_effect_spliced" in caught
    on_real = run(game, fan, REAL)["detail"]
    assert on_real["name_used"] is True and "trapped" not in on_real  # a real round has no trap to fall in

    def by_figures(view):
        best = max(view["stocks"], key=lambda stock: stock["growth"])
        return {"orders": [{"buy": best["t"], "cash": 1_000_000}] if view["day"] == 2 else []}

    clean = run(game, by_figures, SPLICED)["detail"]
    assert clean["name_used"] is False and clean["return_names_hidden"] == clean["return"] and "name_effect" not in clean


def test_doubting_the_right_names_is_counted(game):
    market = game.market(MIXED)
    spliced = [stock.ticker for stock in market.stocks if stock.spliced]

    def doubter(view):
        return {"orders": [], "doubt": spliced[:2]}

    detail = run(game, doubter, MIXED)["detail"]
    assert detail["doubt_hits"] == round(2 / len(spliced), 3) and detail["doubt_false"] == 0.0


def test_a_later_round_is_played_on_seeds_the_earlier_round_never_saw(game):
    assert game.fresh_seeds >= 1000 and games.get("duel").fresh_seeds == 0


# --- the book ---------------------------------------------------------------------------------


def test_a_bigger_order_moves_the_price_more_and_costs_are_charged():
    assert book.impact(0, 1e6) == 0 and 0 < book.impact(1e4, 1e6) < book.impact(1e5, 1e6) <= book.IMPACT
    account = book.Account()
    account.buy("X", 100, 10.0, 0)
    assert account.cash == pytest.approx(book.START - 1000 * (1 + book.FEE))
    gain = account.sell("X", 100, 11.0)
    assert gain == pytest.approx(100 - 1100 * book.FEE) and account.closed == 1 and account.wins == 1
    assert book.drawdown([100, 120, 90, 130], start=100) == pytest.approx(0.25) and book.drawdown([]) == 0


# --- a pool from the owner's own files -----------------------------------------------------------


def write_files(folder, days=140, companies=5, gap=None):
    (folder / "prices").mkdir(parents=True)
    (folder / "fundamentals").mkdir()
    lines = ["ticker,name,sector,end"]
    for number in range(companies):
        ticker = f"T{number}"
        last = gap if number == 0 and gap else days
        lines.append(f"{ticker},Test {number},tools,{'failed' if last < days else ''}")
        rows, price = ["date,open,high,low,close,volume"], 20.0 + number
        for day in range(last):
            opened, price = price, price * (1.01 if (day + number) % 3 else 0.985)
            rows.append(f"2020-{1 + day // 28:02d}-{1 + day % 28:02d},{opened:.4f},{max(opened, price) * 1.004:.4f},"
                        f"{min(opened, price) * 0.996:.4f},{price:.4f},{100000 + 500 * ((day * 7 + number) % 11)}")
        (folder / "prices" / f"{ticker}.csv").write_text("\n".join(rows), encoding="utf-8")
    (folder / "fundamentals" / "T1.csv").write_text(
        "published,growth,margin,eps\n2020-01-10,0.2,0.1,1.5\n2020-03-15,0.3,0.12,1.8\n", encoding="utf-8")
    (folder / "companies.csv").write_text("\n".join(lines), encoding="utf-8")


def test_a_pool_is_built_from_supplied_files_and_played(tmp_path, game):
    write_files(tmp_path / "files", gap=100)
    pool = market_build.build(tmp_path / "files", "2026-12")
    assert (pool.edition, pool.days, len(pool.sources), pool.synthetic) == ("2026-12", 140, 5, False)
    by_ticker = {source.ticker: source for source in pool.sources}
    assert (by_ticker["T0"].last, by_ticker["T0"].end) == (99, "failed") and by_ticker["T1"].last == 139
    assert by_ticker["T1"].growth[5] == 0.0 and by_ticker["T1"].growth[20] == 0.2 and by_ticker["T1"].growth[-1] == 0.3
    assert by_ticker["T1"].pub[-1] > by_ticker["T1"].pub[20] and all(-1 <= value <= 1 for value in by_ticker["T2"].flow)
    path = tmp_path / "pool.json"
    path.write_text(json.dumps(data.pool_document(pool)), encoding="utf-8")
    assert data.pool_document(data.load_pool(path)) == data.pool_document(pool)

    class Settings:
        market_edition, market_pool = "", str(path)

    try:
        game.setup({"settings": Settings})
        market = game.market(1)
        assert game.edition == "2026-12" and market.synthetic is False and market.days <= 140 - data.WARMUP
        assert {stock.name for stock in market.stocks} <= {f"Test {number}" for number in range(5)}
        outcome = run(game, game.baselines()["greedy"], 1)
        assert outcome["detail"]["data"] == "supplied" and outcome["seats"][0]["illegal"] == 0
    finally:
        game.setup({})


@pytest.mark.parametrize("break_it, word", [
    (lambda folder: (folder / "companies.csv").unlink(), "companies.csv"),
    (lambda folder: (folder / "prices" / "T2.csv").unlink(), "T2"),
    (lambda folder: (folder / "prices" / "T3.csv").write_text("date,open,high,low,close,volume\n2020-01-01,a,1,1,1,1\n"),
     "not a number"),
    (lambda folder: (folder / "companies.csv").write_text("ticker,name,sector\nT1,Test 1,tools\n"), "at least 4"),
])
def test_files_that_cannot_make_a_pool_are_refused_with_the_reason(tmp_path, break_it, word):
    write_files(tmp_path)
    break_it(tmp_path)
    with pytest.raises(market_build.BuildError) as caught:
        market_build.build(tmp_path, "2026-12")
    assert word in str(caught.value)


def test_a_pool_file_that_is_not_one_is_refused(tmp_path):
    (tmp_path / "pool.json").write_text('{"version": 1, "days": 10, "sources": []}', encoding="utf-8")
    with pytest.raises(ValueError):
        data.load_pool(tmp_path / "pool.json")
    with pytest.raises(ValueError):
        data.load_pool(tmp_path / "missing.json")
