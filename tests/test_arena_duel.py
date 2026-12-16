"""The card duel: the engine keeps its promises to the referee, hides what it must, and stays balanced."""

from __future__ import annotations

import inspect
import json
import random

import pytest

from trefoil.arena import games
from trefoil.arena.game import Game, random_bot
from trefoil.arena.games import duel
from trefoil.arena.games.duel_cards import DECK, HEROES, hero_text
from trefoil.arena.limits import count_tokens

G = duel.GAME
SAFE = {"pass", "end", "discard", "pick"}


def play(seed: int, bots, picks: random.Random | None = None):
    """One match through the public interface; ``picks`` replaces the bots in the hero pick."""
    state = G.new(seed)
    actions = []
    while G.result(state) is None:
        seat = G.to_move(state)
        view = G.view(state, seat)
        action = picks.choice(view["legal"]) if picks is not None and view["phase"] == "pick" else bots[seat](view)
        actions.append(action)
        G.apply(state, action)
        assert len(actions) <= G.max_decisions
    return G.result(state), actions


def test_registered_and_shaped_like_a_game():
    assert games.get("duel") is G
    assert isinstance(G, Game) and G.name == "duel" and G.seats == 2
    assert set(G.baselines()) == {"random", "greedy"}
    assert len(HEROES) == 20 and sum(copies for _, _, copies, _ in DECK) == len(duel._CARDS)


def test_same_seed_same_match():
    bots = (random_bot, G.baselines()["greedy"])
    for seed in (1, 7, 42):
        first, second = play(seed, bots), play(seed, bots)
        assert first == second
    assert play(1, bots)[1] != play(2, bots)[1]


def check_view(state, seat: int) -> None:
    view = G.view(state, seat)
    text = json.dumps(view, ensure_ascii=False)
    assert len(text.encode()) < 5000
    assert "events" not in view and "history" not in view and view["seat"] == seat
    assert ("legal" in view) == (G.to_move(state) == seat)
    for hero in view["heroes"]:
        assert ("hand" in hero) == (hero["seat"] == seat)
        if "hand" in hero:
            assert len(hero["hand"]) == hero["cards"]
    if view["phase"] == "pick":
        other = {offer["id"] for offer in G.view(state, 1 - seat)["offer"]}
        assert not other & {offer["id"] for offer in view["offer"]}
    assert "order" not in text and not isinstance(view["deck"], list)


def test_random_playouts_always_end_and_never_leak():
    kinds = set()
    for seed in range(120):
        rng = random.Random(seed)
        state = G.new(seed)
        steps = 0
        while G.result(state) is None:
            legal = G.legal(state)
            assert legal, "legal must not be empty while the match runs"
            assert legal[-1]["type"] in SAFE and G.fallback(state) == legal[-1]
            assert G.to_move(state) in (0, 1)
            if steps % 5 == 0:
                check_view(state, 0)
                check_view(state, 1)
                assert all(0.0 <= G.evaluate(state, seat) <= 1.0 for seat in (0, 1))
            action = rng.choice(legal)
            kinds.add(action.get("skill", action["type"]))
            for event in G.apply(state, action):
                assert set(event) <= {"kind", "text", "seat", "private"} and event["text"]
            steps += 1
            assert steps <= G.max_decisions
        assert G.legal(state) == [] and G.to_move(state) is None
        check_view(state, 0)
    skills = {"gift", "pilfer", "close", "blaze", "deduce", "burden", "bank", "trade", "expose", "aegis", "mend",
              "cycle", "mark", "rush", "rest", "swap", "contest", "charge", "invert"}
    assert skills <= kinds, skills - kinds


def test_clone_is_independent_and_exact():
    rng = random.Random(5)
    state = G.new(5)
    for _ in range(40):
        if G.result(state) is not None:
            break
        action = rng.choice(G.legal(state))
        twin = G.clone(state)
        before = json.dumps([G.view(state, 0), G.view(state, 1)], sort_keys=True)
        G.apply(twin, action)
        assert json.dumps([G.view(state, 0), G.view(state, 1)], sort_keys=True) == before
        G.apply(state, action)
        assert json.dumps(G.view(state, 0), sort_keys=True) == json.dumps(G.view(twin, 0), sort_keys=True)


def test_illegal_actions_are_refused():
    state = G.new(3)
    with pytest.raises(ValueError):
        G.apply(state, {"type": "end"})
    with pytest.raises(ValueError):
        G.apply(state, {"type": "pick", "front": "nobody", "back": "nobody"})


def check_result(result) -> None:
    assert set(result) == {"scores", "ranking", "reason", "detail"}
    assert len(result["scores"]) == 2 and abs(sum(result["scores"]) - 1.0) < 1e-9
    assert all(0.0 <= score <= 1.0 for score in result["scores"])
    assert sorted(result["ranking"]) == [0, 1] and result["reason"]
    assert result["scores"][result["ranking"][0]] >= result["scores"][result["ranking"][1]]


def test_result_and_adjudication_shape():
    greedy = G.baselines()["greedy"]
    for seed in range(20):
        check_result(play(seed, (greedy, greedy))[0])
    fresh = G.new(9)
    check_result(G.adjudicate(fresh))
    assert G.adjudicate(fresh)["scores"] == [0.5, 0.5]
    rng = random.Random(9)
    for _ in range(25):
        G.apply(fresh, rng.choice(G.legal(fresh)))
    check_result(G.adjudicate(fresh))
    assert G.result(fresh) is None


def test_greedy_beats_random():
    greedy = G.baselines()["greedy"]
    as_first = sum(play(seed, (greedy, random_bot))[0]["scores"][0] for seed in range(60)) / 60
    as_second = sum(play(seed, (random_bot, greedy))[0]["scores"][1] for seed in range(60)) / 60
    assert as_first > 0.75 and as_second > 0.75


def test_cards_and_seats_are_balanced():
    """Greedy against greedy with random hero picks: no card and no seat far from even.

    docs/arena/DUEL.md has the 30,000-match table (every card between 46% and 55%); this is the
    same measurement at a size that runs in seconds, with a band wide enough for its sample."""
    greedy = G.baselines()["greedy"]
    held = dict.fromkeys(HEROES, 0)
    won = dict.fromkeys(HEROES, 0.0)
    first = 0.0
    matches = 1200
    for seed in range(matches):
        result = play(seed, (greedy, greedy), picks=random.Random(seed))[0]
        first += result["scores"][0]
        for seat in (0, 1):
            for hero in result["detail"]["heroes"][seat]:
                held[hero] += 1
                won[hero] += result["scores"][seat]
    assert 0.44 < first / matches < 0.56
    rates = {hero: won[hero] / held[hero] for hero in HEROES}
    assert min(held.values()) > 150
    assert all(0.36 < rate < 0.64 for rate in rates.values()), rates


def test_rules_name_every_card_and_number():
    rules = G.rules()
    for hero_id, hero in HEROES.items():
        assert f"`{hero_id}`" in rules and hero["name"] in rules and hero_text(hero_id) in rules
        assert "{" not in hero_text(hero_id)
    for kind, name, _, what in DECK:
        assert f"`{kind}`" in rules and name in rules and what in rules
    assert len(rules.split()) < 2600
    for word in ("pick", "prep", "discard", "in_reach", "hand_limit", "round_cap"):
        assert word in rules


def test_probes_read_views_only():
    probes = G.probes()
    assert 5 <= len(probes) <= 7 and len({probe.name for probe in probes}) == len(probes)
    greedy = G.baselines()["greedy"]
    seen = {probe.name: [] for probe in probes}
    for seed in range(40):
        state = G.new(seed)
        while G.result(state) is None:
            seat = G.to_move(state)
            view = G.view(state, seat)
            action = greedy(view)
            if view["phase"] != "pick":
                for probe in probes:
                    verdict = probe.test(view, action)
                    assert verdict in (True, False, None)
                    if verdict is not None:
                        seen[probe.name].append(verdict)
            G.apply(state, action)
    assert all(seen.values()), [name for name, hits in seen.items() if not hits]
    for name in ("heals_when_low", "hits_weakest", "keeps_dodge", "brew_first", "equips_gear"):
        assert sum(seen[name]) / len(seen[name]) > 0.9, name


def test_token_cap_fits_a_bot_well_beyond_greedy():
    size = count_tokens(inspect.getsource(duel.greedy_bot))
    assert not size.problem
    assert 2 * size.tokens < G.token_cap < 3 * size.tokens
