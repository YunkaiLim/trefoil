"""The pet skirmish: the engine keeps its promises to the referee, replays exactly, and its pets counter one another."""

from __future__ import annotations

import inspect
import json
import random

import pytest

from trefoil.arena import games
from trefoil.arena.game import Game, random_bot
from trefoil.arena.games import skirmish
from trefoil.arena.games import skirmish_data as data
from trefoil.arena.limits import count_tokens

G = skirmish.GAME
GREEDY = G.baselines()["greedy"]
YARDSTICK = (
    "chart", "ring_level_of", "_cheb", "_tile", "_estimate", "_hit_value", "_best_hit", "_act_value", "_move_value",
    "_hit_skills", "_draft_value", "_loadout_value", "_place_value", "greedy_bot",
)


def play(seed: int, bots, check=None):
    """One match through the public interface; returns the result and the actions taken."""
    state = G.new(seed)
    actions = []
    while G.result(state) is None:
        seat = G.to_move(state)
        legal = G.legal(state)
        assert legal, "a running match always has a legal action"
        if check is not None:
            check(state, seat)
        action = bots[seat](G.view(state, seat))
        assert action in legal
        actions.append(action)
        for event in G.apply(state, action):
            assert set(event) <= {"kind", "text", "seat", "private"} and event["kind"] and event["text"]
        assert len(actions) <= G.max_decisions
    return G.result(state), actions


def test_registered_and_shaped_like_a_game():
    assert games.get("skirmish") is G
    assert isinstance(G, Game) and G.name == "skirmish" and G.seats == 3
    assert set(G.baselines()) == {"random", "greedy"}
    assert len(data.PETS) == 10 and len(data.ARENAS) == 4
    for pet in data.PETS.values():
        assert len(pet["skills"]) == 4 and all(name in data.SKILLS for name in (pet["basic"],) + pet["skills"])
        assert data.SKILLS[pet["basic"]]["cost"] == 0 and data.SKILLS[pet["basic"]]["kind"] == "hit"
    for arena in data.ARENAS.values():
        assert len(arena["rows"]) == data.SIZE and all(len(row) == data.SIZE for row in arena["rows"])
        for x, y in data.ANCHORS:  # every start zone has room for two pets
            zone = [arena["rows"][y + dy][x + dx] for dy in (-1, 0, 1) for dx in (-1, 0, 1)]
            assert sum(tile != "#" for tile in zone) >= 6


def test_same_seed_same_match():
    bots = (random_bot, GREEDY, random_bot)
    for seed in (1, 7, 42):
        assert play(seed, bots) == play(seed, bots)
    assert play(1, bots)[1] != play(2, bots)[1]
    set_ups = set()
    for seed in range(40):
        view = G.view(G.new(seed), 0)
        set_ups.add((view["arena"]["id"], str(view["anchors"]), str(view["pool"])))
        assert len(view["pool"]) == 10 - data.ABSENT
    assert len(set_ups) >= 30  # the seed varies the arena, the corners and the two absent pets


def check_view(state, seat: int) -> None:
    for other in range(G.seats):
        view = G.view(state, other)
        text = json.dumps(view, ensure_ascii=False)
        assert len(text.encode()) < 6000
        assert "events" not in view and "history" not in view and view["seat"] == other
        assert ("legal" in view) == (other == seat)
        assert all(name in view["skills"] for pet in view["pets"] for name in [pet["basic"]] + pet["skills"])
    legal = G.legal(state)
    assert G.fallback(state) == legal[-1]
    if state.phase == "battle":
        actor = state.pets[state.actor]
        last = {"type": "move", "pet": actor.id, "to": [actor.x, actor.y]} if state.step == "move" else None
        assert legal[-1] == (last or {"type": "wait", "pet": actor.id})
    assert 0.0 <= G.evaluate(state, seat) <= 1.0


def check_result(result) -> None:
    assert sorted(result["ranking"]) == [0, 1, 2]
    assert all(0.0 <= score <= 1.0 for score in result["scores"]) and sum(result["scores"]) == pytest.approx(1.5)
    points = result["detail"]["points"]
    for better, worse in zip(result["ranking"], result["ranking"][1:], strict=False):
        assert points[better] >= points[worse] and result["scores"][better] >= result["scores"][worse]
    assert result["reason"] and len(result["detail"]["teams"]) == 3


def test_random_playouts_always_end_with_a_well_formed_result():
    rng = random.Random(5)
    bots = [lambda view: rng.choice(view["legal"])] * 3
    for seed in range(25):
        result, actions = play(seed, bots, check=check_view if seed < 6 else None)
        check_result(result)
        assert len(actions) >= 18  # six drafts, six loadouts, six placements, then the fight


def test_a_stopped_match_is_adjudicated_and_clones_do_not_share_state():
    state = G.new(3)
    for _ in range(40):
        G.apply(state, GREEDY(G.view(state, G.to_move(state))))
    copy = G.clone(state)
    before = json.dumps(G.view(state, 0), sort_keys=True)
    for _ in range(10):
        G.apply(copy, G.fallback(copy))
    assert json.dumps(G.view(state, 0), sort_keys=True) == before
    assert G.result(state) is None
    check_result(G.adjudicate(state))


def test_the_engine_does_what_the_rules_say_about_damage():
    state = skirmish.duel_state("spark_ferret", "ink_turtle", "court")
    ferret, turtle = state.pets
    ferret.x, ferret.y, turtle.x, turtle.y = 2, 3, 3, 3
    bite = data.SKILLS["spark_bite"]
    plain = 38 * 65 / 80 * data.DAMAGE_SCALE * 1.3 * 0.77 * 1.2  # volt on tide/stone, the ferret's own boost
    assert skirmish._damage(state, ferret, bite, turtle) == int(plain)
    turtle.status["soaked"] = 2
    turtle.status["mark"] = 2
    assert skirmish._damage(state, ferret, bite, turtle) == int(plain * data.SOAKED_VOLT * data.MARK_HIT)
    turtle.guard = 2
    ferret.st["atk"] = 2
    boosted = plain * data.SOAKED_VOLT * data.MARK_HIT * data.GUARD_TAKEN * 1.5
    assert skirmish._damage(state, ferret, bite, turtle) == int(boosted)
    assert skirmish.type_mult("frost", "luan") == pytest.approx(1.3 * 0.77)
    assert skirmish.ring_level_of(0, 3) == 1 and skirmish.ring_level_of(3, 3) == 4


def test_points_reward_damage_and_outlasting():
    state = skirmish.team_state(11, [["zheng", "baize"], ["luan", "fuzhu"], ["komainu", "moss_lynx"]])
    result = skirmish.play(state, [GREEDY] * 3)
    detail = result["detail"]
    alive = [seat for seat in range(3) if any(pet.alive for pet in state.pets if pet.seat == seat)]
    assert len(alive) == 1 and result["reason"] == "last seat standing"
    bonus = [round(total - dealt, 4) for total, dealt in zip(detail["points"], detail["damage"], strict=True)]
    assert sorted(bonus) == [0.0, data.RUNNER_UP_POINTS, data.SURVIVOR_POINTS]
    assert bonus[alive[0]] == data.SURVIVOR_POINTS and all(dealt > 0 for dealt in detail["damage"])


def test_greedy_beats_random():
    total = 0.0
    for seed in range(18):
        bots = [random_bot] * 3
        bots[seed % 3] = GREEDY
        total += play(100 + seed, bots)[0]["scores"][seed % 3]
    assert total / 18 >= 0.85


def test_every_pet_counters_some_and_is_countered_by_some():
    """One-on-one, greedy against greedy, 8 games a pair. The bands are looser than the tuned
    table in docs/arena/SKIRMISH.md so that a small retune does not break the test."""
    table = skirmish.matchups(cells=1)
    for pet, row in table.items():
        assert sum(score >= 0.6 for score in row.values()) >= 2, f"{pet} beats too few"
        assert sum(score <= 0.4 for score in row.values()) >= 2, f"{pet} loses to too few"
        assert 0.25 <= sum(row.values()) / len(row) <= 0.75, f"{pet} is out of band one-on-one"


def test_no_pet_carries_or_sinks_a_team_in_three_seat_play():
    pets, seats = skirmish.trio_scores(60, seed=7)
    assert all(0.33 <= score <= 0.67 for score in pets.values()), pets
    assert all(0.42 <= score <= 0.58 for score in seats), seats


def test_rules_name_everything_a_bot_needs():
    rules = G.rules()
    assert len(rules.split()) < 3000
    for pet_id, pet in data.PETS.items():
        assert pet_id in rules and pet["name"] in rules
    for skill_id in data.SKILLS:
        assert skill_id in rules
    for arena in data.ARENAS:
        assert arena in rules
    for word in ("soaked", "chill", "root", "mark", "flank", "cover", "ring", "energy", '"type": "act"'):
        assert word in rules
    assert str(data.DAMAGE_SCALE) in rules and str(data.CLOCK_CAP) in rules


def test_probes_answer_from_a_view_and_an_action():
    seen = {probe.name: set() for probe in G.probes()}
    assert 5 <= len(seen) <= 7
    state = G.new(9)
    while G.result(state) is None:
        view = G.view(state, G.to_move(state))
        action = GREEDY(view)
        for probe in G.probes():
            answer = probe.test(view, action)
            assert answer in (True, False, None)
            seen[probe.name].add(answer)
        G.apply(state, action)
    assert all(answers - {None} for answers in seen.values()), seen


def test_the_greedy_yardstick_fits_under_the_token_cap_with_room():
    source = "\n\n".join(inspect.getsource(getattr(skirmish, name)) for name in YARDSTICK)
    size = count_tokens(source)
    assert not size.problem
    assert 2.0 * size.tokens <= G.token_cap <= 3.0 * size.tokens
