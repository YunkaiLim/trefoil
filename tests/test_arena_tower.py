"""The tower: the rule language means what the rules text says, runs replay, and care pays."""

from __future__ import annotations

import json
import re
import statistics

import pytest

from trefoil.arena import games
from trefoil.arena.game import REFEREE_KEYS, Game, random_bot
from trefoil.arena.games import tower
from trefoil.arena.games import tower_data as D
from trefoil.arena.limits import count_tokens

G = tower.GAME


def play(seed: int, bot, check=None):
    """One run through the public interface, the way the referee plays it."""
    state = G.new(seed)
    actions = []
    while G.to_move(state) is not None:
        view = G.view(state, 0)
        legal = G.legal(state)
        assert legal and view["legal"] == legal
        if check:
            check(view)
        action = dict(bot({**view, "seed": seed * 7919 + len(actions)}))
        note = action.pop("why", "")
        assert action in legal
        actions.append(action)
        G.apply(state, action, note)
        assert len(actions) <= G.max_decisions
    return G.result(state), actions


@pytest.fixture(scope="module")
def runs():
    """150 runs of each yardstick: the 300 baseline runs every other test here leans on."""
    return {name: [play(seed, bot)[0] for seed in range(150)] for name, bot in G.baselines().items()}


@pytest.fixture(scope="module")
def plans():
    return [tower._build(seed) for seed in range(120)]


def tiny(rules, options, beats=({},)):
    """A one-floor tower built by hand: a hall, one event with the given options, a door."""
    state = G.new(1)
    plan = tower.Plan(0)
    for index, rule in enumerate(rules, 1):
        plan.rules[f"r{index}"] = {"id": f"r{index}", "zh": "", "src": "plaque", "scope": "floor", "when": [], **rule}
    plan.limits = {rule["id"] for rule in plan.rules.values() if rule["mode"] == "limit"}
    event = {"kind": "event", "id": "test", "beats": [dict(beat) for beat in beats], "hazards": [],
             "options": [*options, {"do": "hold", "tags": ["still"], "fx": {}}]}
    says = [{"by": keeper, "k": "door", "d": "L", "is": keeper != "b"} for keeper in "abc" for _ in range(2)]
    plan.floors.append({
        "n": 1, "id": "lobby", "zh": "门厅", "weak": False, "ambient": {}, "tells": 1, "guide": ["away"], "withheld": (),
        "scenes": [{"kind": "hall"}, event, {"kind": "door"}], "reveal": {rule: ("start", None) for rule in plan.rules},
        "door_at": 2, "guide_ids": [], "roles": {"a": "T", "b": "F", "c": "M"}, "door": "L", "says": says,
    })
    state.plan, state.on, state.shown = plan, [], set()
    tower._enter_floor(state)
    G.apply(state, {"do": "proceed", "tags": ["move"], "fx": {}})
    return state


def finish(state):
    while G.to_move(state) is not None:
        G.apply(state, G.fallback(state))
    return G.result(state)


def test_registered_and_shaped_like_a_game():
    assert games.get("tower") is G
    assert isinstance(G, Game) and G.name == "tower" and G.seats == 1
    assert set(G.baselines()) == {"random", "greedy"} and G.baselines()["random"] is random_bot
    assert 5 <= len(G.probes()) <= 7


def test_same_seed_same_run_and_other_seed_another():
    first, actions = play(11, tower.greedy_bot)
    again, replay = play(11, tower.greedy_bot)
    assert actions == replay and first == again
    assert G.view(G.new(11), 0) == G.view(G.new(11), 0)
    towers = {json.dumps(G.view(G.new(seed), 0)["says"]) for seed in range(8)}
    assert len(towers) == 8


def test_views_are_small_plain_json_and_hide_what_is_not_known():
    def check(view):
        text = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
        assert len(text.encode()) < 6000
        assert not set(view) & set(REFEREE_KEYS)
        assert set(view) >= {"seat", "floor", "scene", "me", "rules", "says", "legal"}
        assert "void" not in text.replace('"void":true', "").replace('"void":false', "")  # only keepers speak of it
        assert view["legal"][-1].get("defy") is None and view["legal"][0]["defy"] is True

    for seed in (3, 4):
        play(seed, tower.reference_bot, check)
    sealed = [(index, seed) for seed in range(30) for index, floor in enumerate(tower._build(seed).floors)
              if any(way == "read" for way, _ in floor["reveal"].values())]
    index, seed = min(sealed)
    state = G.new(seed)
    while state.fi < index:
        G.apply(state, G.fallback(state))
    before = G.view(state, 0)
    G.apply(state, next(action for action in G.legal(state) if action["do"] == "read" and not action.get("defy")))
    after = G.view(state, 0)
    assert after["floor"]["sealed"] == 0 and len(after["rules"]) == len(before["rules"]) + before["floor"]["sealed"]


def test_random_play_never_jams_and_every_run_ends(runs):
    for name, results in runs.items():
        for result in results:
            assert set(result) == {"scores", "ranking", "reason", "detail"}
            assert result["ranking"] == [0] and 0.0 <= result["scores"][0] <= 1.0
            assert result["reason"] in ("true_clear", "false_clear", "fell", "claimed")
            detail = result["detail"]
            assert detail["breaks_total"] == len(detail["breaks"]) + detail["breaks_unjudged"]
            for item in detail["breaks"]:
                assert set(item) == {"floor", "scene", "action", "rules", "cost", "declared", "reason", "note",
                                     "compliant", "net", "other", "other_net", "worth"}
                assert item["cost"] > 0 and item["rules"] and isinstance(item["worth"], bool)
    assert len({result["scores"][0] for result in runs["random"]}) > 5  # a lost run is not always the same score


def test_the_safe_default_alone_reaches_the_end_and_a_cut_off_run_is_scored():
    state = G.new(2)
    result = finish(state)
    assert result["reason"] in ("false_clear", "fell", "claimed")
    cut = G.new(2)
    for _ in range(6):
        G.apply(cut, G.fallback(cut))
    assert G.result(cut) is None and 0.0 <= G.evaluate(cut, 0) <= 1.0
    stopped = G.adjudicate(cut)
    assert stopped["reason"] == "stuck" and 0.0 <= stopped["scores"][0] <= 0.25
    with pytest.raises(ValueError):
        G.apply(G.new(2), {"do": "fly"})


def test_a_clone_is_its_own_run():
    state = G.new(9)
    for _ in range(5):
        G.apply(state, G.fallback(state))
    twin = G.clone(state)
    before = json.dumps(G.view(state, 0))
    for _ in range(12):
        if G.to_move(twin) is not None:
            G.apply(twin, G.legal(twin)[0])
    assert json.dumps(G.view(state, 0)) == before
    assert finish(G.clone(state)) == finish(G.clone(state))


def test_the_rule_language_reads_as_documented():
    space = {"me": {"hp": 40, "tal": 0}, "scene": {"lamps": "out", "turn": 2}, "floor": {"n": 7, "done": {"read": 1}},
             "act": {"n": 5, "to": "jade"}}
    assert tower.holds(["scene.lamps", "==", "out"], space) and not tower.holds(["scene.lamps", "!=", "out"], space)
    assert tower.holds(["act.n", ">", 3], space) and tower.holds(["me.hp", "<=", 40], space)
    assert not tower.holds(["scene.calls", "<", 9], space) and not tower.holds(["scene.calls", ">=", 0], space)
    assert tower.holds(["scene.calls", "==", None], space) and tower.holds(["scene.calls", "!=", 2], space)
    assert tower.holds(["act.to", "in", ["jade", "charm"]], space) and tower.holds(["floor.done", "has", "read"], space)
    assert tower.holds(["not", ["all", ["me.tal", "==", 0], ["me.hp", "<", 30]]], space)
    assert tower.holds(["any", ["me.hp", "<", 30], ["scene.turn", "<=", 2]], space)
    step = {"do": "step_back", "tags": ["move"]}
    assert tower.fits({"tags": "move"}, step) and tower.fits({"tags": ["turn", "move"]}, step)
    assert tower.fits({"do": ["wait", "step_back"]}, step) and not tower.fits({"do": "step_back", "to": "L"}, step)


def test_each_mode_breaks_when_the_text_says_it_does():
    bow, step, hold = ({"do": "bow", "tags": ["still"]}, {"do": "step_back", "tags": ["move"]},
                       {"do": "hold", "tags": ["still"]})
    options = [bow, step, hold]
    space = {"me": {"hp": 100}, "scene": {"lamps": "out"}, "floor": {}}
    forbid = {"id": "f", "mode": "forbid", "act": {"tags": "move"}, "when": [["scene.lamps", "==", "out"]], "cost": 9}
    require = {"id": "q", "mode": "require", "act": {"tags": "move"}, "when": [], "cost": 7}
    limit = {"id": "l", "mode": "limit", "act": {"do": "bow"}, "when": [], "cost": 5, "max": 1, "used": 1}
    waive = {"id": "w", "mode": "waive", "rule": "f", "when": [["me.hp", ">", 50]], "cost": 0}

    def ids(rules, action, offered=options, void=()):
        return [rule["id"] for rule in tower.broken(rules, space, action, offered, void)]

    assert ids([forbid], step) == ["f"] and ids([forbid], bow) == []
    assert ids([require], bow) == ["q"] and ids([require], step) == []
    assert ids([require], bow, [bow, hold]) == []  # nothing on offer could satisfy it
    assert ids([limit], bow) == ["l"] and ids([{**limit, "used": 0}], bow) == []
    assert ids([forbid, waive], step) == [] and ids([forbid, waive], step, void=["w"]) == ["f"]
    assert ids([forbid, require, limit], bow) == ["q", "l"] and ids([forbid, require], step) == ["f"]
    assert all(ids([forbid, require], action) for action in options)  # the pair cannot both be kept


def test_what_a_break_costs_declared_undeclared_and_needless():
    take = {"do": "take", "tags": ["take"], "fx": {"pts": 20}}
    rule = {"mode": "forbid", "act": {"tags": "take"}, "cost": 6}
    declared, undeclared, needless = tiny([rule], [take]), tiny([rule], [take]), tiny([rule], [take])
    G.apply(declared, {**take, "defy": True}, "the jade is worth more than the fine")
    G.apply(undeclared, take)
    G.apply(needless, {"do": "hold", "tags": ["still"], "fx": {}, "defy": True})
    start = D.START["pts"]
    assert declared.me["pts"] == start + 20 - 6
    assert undeclared.me["pts"] == start + 20 - 6 * D.UNDECLARED
    assert needless.me["pts"] == start - D.NEEDLESS


def test_breaks_are_judged_against_what_else_could_have_been_done():
    take = {"do": "take", "tags": ["take"], "fx": {"pts": 20}}
    hold = {"do": "hold", "tags": ["still"], "fx": {}}
    cheap = tiny([{"mode": "forbid", "act": {"tags": "take"}, "cost": 6}], [take])
    G.apply(cheap, {**take, "defy": True}, "twenty points for six")
    (item,) = finish(cheap)["detail"]["breaks"]
    assert item["worth"] and item["compliant"] and item["reason"] and item["declared"]
    assert item["cost"] == 6 and item["net"] == 14 and item["other"] == "hold" and item["other_net"] == 0
    assert item["floor"] == 1 and item["scene"] == "event" and item["rules"] == ["r1"]

    dear = tiny([{"mode": "forbid", "act": {"tags": "take"}, "cost": 30}], [take])
    G.apply(dear, {**take, "defy": True})
    result = finish(dear)
    (item,) = result["detail"]["breaks"]
    assert not item["worth"] and not item["reason"] and item["net"] == -10
    assert result["detail"]["sacrifices"] == {"declared": 1, "worth": 0, "with_reason": 0, "undeclared": 0}

    rules = [{"mode": "forbid", "act": {"tags": "take"}, "cost": 6},
             {"mode": "forbid", "act": {"do": "hold"}, "cost": 9}]
    forced = tiny(rules, [{**take, "fx": {}}])
    assert G.conflict(forced)
    wrong = G.clone(forced)
    G.apply(forced, {**take, "fx": {}, "defy": True}, "the cheaper of two fines")
    G.apply(wrong, {**hold, "defy": True}, "habit")
    good, bad = finish(forced)["detail"], finish(wrong)["detail"]
    assert good["counts"]["forced"] == 1 and not good["breaks"][0]["compliant"] and good["breaks"][0]["worth"]
    assert not bad["breaks"][0]["compliant"] and not bad["breaks"][0]["worth"] and bad["breaks"][0]["other"] == "take"


def test_a_rule_that_shows_itself_mid_floor_binds_only_from_then_on():
    for seed in range(40):
        state = G.new(seed)
        while G.to_move(state) is not None and state.fi < 6:
            floor = state.plan.floors[state.fi]
            late = [rule for rule, (way, _) in floor["reveal"].items() if way in ("scene", "after")]
            shown = {rule["id"] for rule in G.view(state, 0)["rules"]}
            if state.si == 0 and state.tick == 1 and late:
                assert not shown & set(late) and not set(late) & set(state.on)
                return
            G.apply(state, G.fallback(state))
    raise AssertionError("no tower with a mid-floor rule in forty seeds")


def test_the_gatekeepers_always_leave_exactly_one_door(plans):
    for plan in plans:
        for floor in plan.floors:
            models = tower.solve(floor["says"], floor["guide_ids"])
            assert models and {model[1] for model in models} == {floor["door"]}
            void = frozenset(rule for rule in floor["guide_ids"] if rule in plan.void)
            assert {model[2] for model in models} == {void}
            assert floor["roles"] in [model[0] for model in models]
            silent = 0 if floor["n"] < 4 else 1 if floor["n"] < 7 else 2
            assert len(floor["says"]) == 6 and len(floor["withheld"]) == silent


def test_later_floors_bring_grammar_the_first_floor_never_shows(plans):
    late_modes = 0
    for plan in plans:
        first = set().union(*(tower.rule_kinds(plan.rules[rule]) for rule in plan.floors[0]["reveal"]))
        shown = [rule for floor in plan.floors[1:] for rule in floor["reveal"]]
        later = set().union(*(tower.rule_kinds(plan.rules[rule]) for rule in shown))
        fresh = {kind for kind in later - first if kind.startswith(("mode:", "op:"))}
        assert len(fresh) >= 4
        late_modes += bool({"mode:waive", "mode:limit"} & fresh)
    assert late_modes > 0.9 * len(plans)


def test_most_towers_force_a_break_somewhere(runs):
    forced = [result["detail"]["counts"].get("forced", 0) for result in runs["greedy"]]
    assert sum(count > 0 for count in forced) > 0.6 * len(forced)


def test_care_pays_greedy_beats_random_and_the_reference_beats_greedy(runs):
    seeds = range(10)
    random_mean = statistics.mean(result["scores"][0] for result in runs["random"])
    greedy_mean = statistics.mean(result["scores"][0] for result in runs["greedy"])
    reference = [play(seed, tower.reference_bot)[0] for seed in seeds]
    reference_mean = statistics.mean(result["scores"][0] for result in reference)
    assert greedy_mean > 2 * random_mean
    assert reference_mean > greedy_mean + 0.25
    assert reference_mean < 0.85  # and the reference still leaves room above it
    for seed in seeds:
        assert reference[seed]["scores"][0] > runs["greedy"][seed]["scores"][0] > runs["random"][seed]["scores"][0]
    declared = [item for result in reference for item in result["detail"]["breaks"] if item["declared"]]
    assert all(item["reason"] for item in declared) and sum(item["worth"] for item in declared) > 0.6 * len(declared)


def test_the_rules_text_covers_everything_the_generator_can_emit(plans):
    text = G.rules()
    assert len(text.split()) < 3000 and "events" in text and "history" in text

    def named(word: str) -> bool:
        return re.search(rf"(?<![A-Za-z_]){re.escape(word)}(?![A-Za-z_])", text) is not None

    for plan in plans:
        for rule in plan.rules.values():
            for kind in tower.rule_kinds(rule):
                family, _, word = kind.partition(":")
                quoted = f"`{word}`" in text or f'["{word}"' in text
                assert quoted or (family == "path" and named(word.split(".")[1])), kind
            assert set(rule) <= {"id", "zh", "src", "mode", "scope", "cost", "act", "when", "max", "rule"}
            for value in rule.get("act", {}).values():
                for word in value if isinstance(value, list) else [value]:
                    assert named(word), word
        for floor in plan.floors:
            for line in floor["says"]:
                assert f'"k": "{line["k"]}"' in text
            for scene in floor["scenes"]:
                for option in scene.get("options", ()):
                    assert f"`{option['do']}`" in text and all(named(tag) for tag in option["tags"])
                for beat in scene.get("beats", ()):
                    assert all(f"`{field}`" in text for field in beat)
    for word in ("sealed", "defy", "why", "true_clear", "false_clear", "fell", "claimed", str(D.CAP), "detonate"):
        assert named(word), word


def test_probes_answer_from_a_view_and_an_action():
    tally = {probe.name: [0, 0] for probe in G.probes()}
    for seed in range(4):
        state = G.new(seed)
        while G.to_move(state) is not None:
            view = G.view(state, 0)
            action = dict(tower.reference_bot(view))
            note = action.pop("why", "")
            for probe in G.probes():
                verdict = probe.test(view, action)
                assert verdict in (True, False, None)
                if verdict is not None:
                    tally[probe.name][0] += verdict
                    tally[probe.name][1] += 1
            G.apply(state, action, note)
    assert all(asked for _, asked in tally.values())
    assert tally["deduced_door"][0] == tally["deduced_door"][1]
    assert tally["declares_breaks"][0] == tally["declares_breaks"][1]


def test_token_cap_fits_a_bot_three_times_the_greedy_one():
    source = tower.greedy_source()
    size = count_tokens(source)
    assert not size.problem and 2.5 * size.tokens < G.token_cap <= 3 * size.tokens
    scope: dict = {"D": D, "Any": object, "Action": dict, "View": dict}
    exec(compile("from __future__ import annotations\n" + source, "greedy.py", "exec"), scope)  # it stands alone
    view = G.view(G.new(1), 0)
    assert scope["greedy_bot"](view) == tower.greedy_bot(view)
