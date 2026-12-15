"""The raid game, its 3D replay page and the opt-in rendering test. Offline; Node only where it exists."""

from __future__ import annotations

import json
import random
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from trefoil.arena import games, render_task, replay3d
from trefoil.arena.game import REFEREE_KEYS, random_bot
from trefoil.arena.games import raid
from trefoil.arena.limits import count_tokens

GAME = raid.GAME
NODE = shutil.which("node") or next((path for path in ("/opt/node22/bin/node",) if Path(path).exists()), None)
DETAIL = {
    "picked_up", "spent", "bought", "carried", "exit_round", "exit_distance", "extracted", "out_round", "hidden_rounds",
    "shots", "hits", "dealt", "taken", "kills", "end", "end_round",
}


def playout(seed: int, bots: list, check=None) -> dict:
    state = GAME.new(seed)
    count = 0
    while GAME.result(state) is None:
        seat = GAME.to_move(state)
        view = GAME.view(state, seat)
        action = bots[seat](view)
        if check:
            check(state, seat, view, action)
        for event in GAME.apply(state, action):
            assert set(event) <= {"kind", "text", "seat", "private"} and event["kind"] and event["text"]
        count += 1
        assert count <= GAME.max_decisions
    return GAME.result(state)


def place(state, seat: int, cell: int, **fields) -> None:
    me = state.seats[seat]
    me.cell = cell
    for name, value in fields.items():
        setattr(me, name, value)
    state._legal = None


def round_of(state, actions: dict[int, dict]) -> list[dict]:
    """Play one whole round: the given actions, and wait for every other seat."""
    events = []
    start = state.round
    while GAME.result(state) is None and state.round == start:
        seat = GAME.to_move(state)
        events += GAME.apply(state, actions.get(seat, {"do": "wait"}))
    return events


@pytest.fixture(scope="module")
def record() -> dict:
    bots = [raid.greedy_bot, raid.Reference(), raid.Reference(margin=0, leash=99)]
    return raid.record_match(bots, 11, ["a", "b", "c"])


def test_registered_and_shaped() -> None:
    assert games.get("raid") is GAME and "raid" in games.names()
    assert GAME.seats == 3 and GAME.revisions == 5
    assert set(GAME.baselines()) == {"random", "greedy"} and GAME.baselines()["random"] is random_bot
    state = GAME.new(1)
    assert len(state.grid.cells) == raid.W * raid.D * raid.H >= 14 * 14 * 3
    assert all(seat.weapon == "" and seat.speed == 1 for seat in state.seats)


def test_map_is_connected_and_furnished() -> None:
    for seed in range(12):
        state = GAME.new(seed)
        cells = state.grid.cells
        steps = state.grid.bfs(state.seats[0].cell)[0]
        assert all(steps[cell] >= 0 for cell, mark in enumerate(cells) if mark != "#")
        for level in range(raid.H):
            marks = cells[level * raid.LEVEL:(level + 1) * raid.LEVEL]
            assert marks.count("S") == raid.SHOPS
            assert marks.count("H") == raid.CABINETS and marks.count("c") == raid.COVERS
            assert sum(mark != "#" for mark in marks) >= raid.MIN_OPEN
        assert len(state.coins) == sum(pile[0] for pile in raid.COIN_PILES)
        assert sorted(state.weapons.values()) == sorted(kind for kinds in raid.WEAPON_PILES for kind in kinds)
        assert len({seat.cell for seat in state.seats}) == 3 and all(seat.cell < raid.LEVEL for seat in state.seats)


def test_same_seed_same_match() -> None:
    def bots() -> list:
        return [raid.greedy_bot, random_bot, raid.Reference()]

    first, second = raid.record_match(bots(), 5), raid.record_match(bots(), 5)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert json.dumps(raid.record_match(bots(), 6)["frames"][0]) != json.dumps(first["frames"][0])


def test_fuzz_random_playouts_end_cleanly() -> None:
    rng = random.Random(3)

    def wild(view: dict) -> dict:
        return rng.choice(view["legal"])

    def check(state, seat, view, action) -> None:
        legal = GAME.legal(state)
        assert legal and legal[-1] == {"do": "wait"} and view["legal"] == legal and view["seat"] == seat
        assert len(json.dumps(view)) < 6000 and not set(view) & set(REFEREE_KEYS)
        assert 0.0 <= GAME.evaluate(state, seat) <= 1.0

    for seed in range(25):
        result = playout(seed, [wild, wild, wild], check)
        assert set(result) == {"scores", "ranking", "reason", "detail"}
        assert all(0.0 <= score <= 1.0 for score in result["scores"])
        assert sorted(result["ranking"]) == [0, 1, 2]
        assert result["scores"][result["ranking"][0]] == max(result["scores"])
        assert result["detail"]["rounds"] <= raid.EXIT_LAST + raid.EXIT_OPEN - 1
        for seat in result["detail"]["seats"]:
            assert set(seat) == DETAIL and seat["end"]
            assert seat["carried"] <= seat["picked_up"] - seat["spent"] + 200 and seat["spent"] == sum(
                raid.PRICES[item] * count for item, count in seat["bought"].items())


def test_illegal_action_is_refused_and_cap_adjudicates() -> None:
    state = GAME.new(2)
    with pytest.raises(ValueError):
        GAME.apply(state, {"do": "extract"})
    with pytest.raises(ValueError):
        GAME.apply(state, {"do": "move", "to": [99, 0, 0]})
    assert GAME.fallback(state) == {"do": "wait"}
    result = GAME.adjudicate(state)
    assert result["reason"] == "stopped at the decision cap" and result["scores"] == [0.12, 0.12, 0.12]
    assert result["detail"]["placing"] == [0.5, 0.5, 0.5] and GAME.to_move(state) is None


def test_view_shows_only_what_is_in_sight() -> None:
    def check(state, seat, view, action) -> None:
        me = state.seats[seat]
        level = me.cell // raid.LEVEL
        linked = {cell // raid.LEVEL: cell for cell in state.grid.links.get(me.cell, ())}

        def near(cell: int) -> bool:
            if cell // raid.LEVEL == level:
                return raid.cheb(me.cell, cell) <= raid.SIGHT
            return cell // raid.LEVEL in linked and raid.cheb(linked[cell // raid.LEVEL], cell) <= 1

        for other in view["seats"]:
            real = state.seats[other["seat"]]
            assert other["seat"] != seat and real.status == "in"
            assert raid.cell_of(other["pos"]) == real.cell and near(real.cell)
            if real.hidden:
                assert real.cell // raid.LEVEL == level and raid.cheb(me.cell, real.cell) <= 1
        for pile in view["coins"]:
            assert state.coins[raid.cell_of(pile)] == pile[3] and near(raid.cell_of(pile))
        for pile in view["weapons"]:
            assert state.weapons[raid.cell_of(pile)] == pile[3] and near(raid.cell_of(pile))
        if state.round < state.exit_round:
            assert view["exit"] is None and {"do": "extract"} not in view["legal"]
            assert GAME.snapshot(state)["frame"]["exit"] is None and "exit" not in GAME.snapshot(state)["static"]
        else:
            assert view["exit"] == {"pos": raid.pos_of(state.exit_cell),
                "closes": state.exit_round + raid.EXIT_OPEN - 1}

    for seed in range(8):
        playout(seed, [raid.greedy_bot, raid.Reference(), raid.greedy_bot], check)


def test_walls_block_sight_and_cabinets_hide() -> None:
    blocked = hidden = False
    for seed in range(40):
        state = GAME.new(seed)
        cells = state.grid.cells
        for cell, mark in enumerate(cells):
            x = cell % raid.W
            if not blocked and mark != "#" and x + 2 < raid.W and cells[cell + 1] == "#" and cells[cell + 2] != "#":
                place(state, 0, cell)
                place(state, 1, cell + 2)
                assert GAME.view(state, 0)["seats"] == [] and not any(a["do"] == "shoot" for a in GAME.legal(state))
                blocked = True
            if not hidden and mark == "H" and x + 3 < raid.W and cells[cell + 1] != "#" and cells[cell + 2] != "#":
                state = GAME.new(seed)
                place(state, 1, cell, hidden=True)
                place(state, 0, cell + 2, weapon="rifle")
                place(state, 2, state.seats[2].cell)
                assert GAME.view(state, 0)["seats"] == [] and not any(a["do"] == "shoot" for a in GAME.legal(state))
                GAME.apply(state, {"do": "wait"})
                assert not any(a["do"] in ("shoot", "hide") for a in GAME.legal(state))  # seat 1, hidden
                state = GAME.new(seed)
                place(state, 1, cell, hidden=True)
                place(state, 0, cell + 1, weapon="rifle")
                assert [other["hidden"] for other in GAME.view(state, 0)["seats"] if other["seat"] == 1] == [True]
                assert {"do": "shoot", "at": 1} in GAME.legal(state)
                hidden = True
        if blocked and hidden:
            break
    assert blocked and hidden


def test_rounds_are_simultaneous() -> None:
    state = GAME.new(4)
    cells = state.grid.cells
    cell = next(c for c, mark in enumerate(cells) if mark == "." and cells[c + 1] == "." and c % raid.W < raid.W - 1)
    place(state, 0, cell, weapon="shotgun")
    place(state, 1, cell + 1, weapon="shotgun")
    before = GAME.view(state, 1)["seats"]
    move = next(action for action in GAME.legal(state) if action["do"] == "move")
    GAME.apply(state, move)
    assert GAME.to_move(state) == 1 and GAME.view(state, 1)["seats"] == before  # seat 0 has not moved yet
    state = GAME.new(4)
    place(state, 0, cell, weapon="shotgun")
    place(state, 1, cell + 1, weapon="shotgun")
    events = round_of(state, {0: {"do": "shoot", "at": 1}, 1: {"do": "shoot", "at": 0}})
    assert state.seats[0].shots == state.seats[1].shots == 1 and state.round == 2
    assert state.seats[0].taken == 40 * state.seats[1].hits and state.seats[1].taken == 40 * state.seats[0].hits
    assert any(event["kind"] == "noise" and "private" not in event for event in events)
    assert all(event.get("private") in (0, 1) for event in events if event["kind"] in ("shot", "hit"))


def test_shop_pickups_death_and_extraction() -> None:
    state = GAME.new(9)
    shop = state.grid.cells.index("S")
    place(state, 0, shop, coins=30)
    assert [action["item"] for action in GAME.legal(state) if action["do"] == "buy"] == list(raid.PRICES)
    for item in ("boots", "rifle", "armour", "medkit"):
        round_of(state, {0: {"do": "buy", "item": item}})
    me = state.seats[0]
    assert (me.speed, me.weapon, me.armour, me.medkits, me.coins) == (2, "rifle", raid.ARMOUR, 1, 30 - 6 - 11 - 8 - 4)
    assert not any(a["do"] == "buy" and a["item"] in ("boots", "pistol", "rifle", "armour") for a in GAME.legal(state))
    assert any(a["do"] == "move" and state.grid.bfs(shop)[0][raid.cell_of(a["to"])] == 2 for a in GAME.legal(state))
    pile = next(cell for cell in state.coins if state.grid.bfs(shop)[0][cell] > 0)
    value = state.coins[pile]
    place(state, 0, state.grid.bfs(pile)[1][shop] if state.grid.bfs(pile)[0][shop] == 1 else state.grid.adj[pile][0])
    round_of(state, {0: {"do": "move", "to": raid.pos_of(pile)}})
    assert me.cell == pile and me.coins == 1 + value and pile not in state.coins
    target = state.grid.adj[pile][0]
    place(state, 1, target, hp=5, coins=7)
    for _ in range(30):
        if state.seats[1].status == "dead":
            break
        round_of(state, {0: {"do": "shoot", "at": 1}})
    assert state.seats[1].status == "dead" and state.coins[target] >= 7 and me.kills == 1 and me.dealt >= 30
    state.exit_round, state.exit_cell = state.round, me.cell
    state._legal = None
    assert {"do": "extract"} in GAME.legal(state) and GAME.view(state, 0)["exit"]["pos"] == raid.pos_of(me.cell)
    carried = me.coins
    round_of(state, {0: {"do": "extract"}})
    assert me.status == "out" and GAME.to_move(state) == 2
    result = GAME.adjudicate(state)
    detail = result["detail"]["seats"]
    assert detail[0]["extracted"] and detail[0]["carried"] == carried and detail[0]["bought"]["rifle"] == 1
    assert detail[1]["end"] == "killed by seat 0" and detail[2]["end"] == "missed the exit"
    assert result["ranking"][0] == 0 and result["scores"][0] > 0.3 > result["scores"][2] > result["scores"][1]


def test_exit_differs_across_seeds_and_closes() -> None:
    states = [GAME.new(seed) for seed in range(60)]
    rounds = {state.exit_round for state in states}
    assert min(rounds) >= raid.EXIT_FIRST and max(rounds) <= raid.EXIT_LAST and len(rounds) >= 10
    assert len({state.exit_cell for state in states}) >= 40
    assert len({state.exit_cell // raid.LEVEL for state in states}) == 3
    result = playout(1, [lambda view: view["legal"][-1]] * 3)
    assert result["reason"] == "the exit closed"
    assert result["detail"]["rounds"] == states[1].exit_round + raid.EXIT_OPEN - 1
    seats = result["detail"]["seats"]
    assert all(seat["end"] == "missed the exit" and seat["exit_distance"] is not None for seat in seats)


def test_greedy_beats_random_and_matches_are_fast() -> None:
    greedy = other = 0.0
    began = time.perf_counter()
    for seed in range(12):
        scores = playout(seed, [raid.greedy_bot, random_bot, random_bot])["scores"]
        greedy += scores[0]
        other += (scores[1] + scores[2]) / 2
    assert greedy > other + 1.5
    assert (time.perf_counter() - began) / 12 < 0.25  # about 15 ms where this was written
    assert sum(playout(seed, [raid.Reference(), raid.greedy_bot,
        raid.greedy_bot])["scores"][0] for seed in range(12)) > greedy / 2


def test_clone_is_independent() -> None:
    state = GAME.new(3)
    for _ in range(7):
        GAME.apply(state, GAME.legal(state)[0])
    copy = GAME.clone(state)
    assert json.dumps(GAME.snapshot(copy)) == json.dumps(GAME.snapshot(state))
    for _ in range(9):
        GAME.apply(copy, GAME.legal(copy)[0])
    assert json.dumps(GAME.snapshot(copy)["frame"]) != json.dumps(GAME.snapshot(state)["frame"])
    twin = GAME.new(3)
    for _ in range(7):
        GAME.apply(twin, GAME.legal(twin)[0])
    assert json.dumps(GAME.snapshot(twin)) == json.dumps(GAME.snapshot(state))


def test_probes_fire_and_answer_plainly() -> None:
    probes = GAME.probes()
    assert 5 <= len(probes) <= 7 and len({probe.name for probe in probes}) == len(probes)
    seen = {probe.name: [0, 0] for probe in probes}

    def check(state, seat, view, action) -> None:
        for probe in probes:
            verdict = probe.test(view, action)
            assert verdict in (True, False, None)
            if verdict is not None:
                seen[probe.name][0] += 1
                seen[probe.name][1] += verdict

    for seed in range(30):
        playout(seed, [raid.greedy_bot, raid.Reference(), raid.greedy_bot], check)
    assert seen["extract"][0] == seen["extract"][1] > 0 and seen["no_fists_against_guns"][0] > 0
    assert seen["leave_on_time"][1] > 0.8 * seen["leave_on_time"][0] > 0 and seen["fire_when_armed"][1] > 0
    by = {probe.name: probe.test for probe in probes}
    state = GAME.new(9)
    cabinet = state.grid.cells.index("H")
    place(state, 0, cabinet, hp=30, medkits=1)
    place(state, 1, state.grid.adj[cabinet][0], weapon="pistol")
    view = GAME.view(state, 0)
    assert by["hide_when_weak"](view, {"do": "hide"}) is True and by["hide_when_weak"](view, {"do": "wait"}) is False
    assert by["heal_when_low"](view, {"do": "heal"}) is True and by["heal_when_low"](view, {"do": "wait"}) is False
    assert by["no_fists_against_guns"](view, {"do": "shoot", "at": 1}) is False
    place(state, 0, state.grid.cells.index("S"), hp=100, coins=6)
    view = GAME.view(state, 0)
    assert by["boots_first"](view, {"do": "buy", "item": "boots"}) is True
    assert by["boots_first"](view, {"do": "wait"}) is False
    assert by["hide_when_weak"](view, {"do": "wait"}) is None and by["heal_when_low"](view, {"do": "wait"}) is None


def test_rules_and_token_cap() -> None:
    rules = GAME.rules()
    assert len(rules.split()) < 2500
    for word in (
        "cover", "shop", "cabinet", "stairs", "coins", "pistol", "shotgun", "rifle", "armour", "medkit", "boots",
            "exit",
        "wait",
        "extract", "hide", "heal", "shoot", "move", "buy", '"legal"', '"heard"', '"took"', "Chebyshev",
    ):
        assert word in rules, word
    numbers = (raid.SIGHT, raid.EXIT_FIRST, raid.EXIT_LAST, raid.EXIT_OPEN, raid.PAR, raid.ARMOUR, raid.MEDKIT)
    for number in numbers + (raid.DAMAGE_PAR,):
        assert str(number) in rules
    for item, price in raid.PRICES.items():
        assert f"{item} {price}" in rules
    size = count_tokens(raid.greedy_source())
    assert not size.problem and 2.2 * size.tokens <= GAME.token_cap <= 2.8 * size.tokens
    compile(raid.greedy_source(), "greedy", "exec")


def test_record_and_replay_page(record: dict, tmp_path: Path) -> None:
    assert record["game"] == "raid" and record["seed"] == 11 and record["labels"] == ["a", "b", "c"]
    assert [frame["round"] for frame in record["frames"]] == list(range(len(record["frames"])))
    assert all(frame["pending"] == 0 and len(frame["seats"]) == 3 for frame in record["frames"])
    assert all(0 < event["frame"] < len(record["frames"]) for event in record["events"])
    assert record["result"]["detail"]["rounds"] == len(record["frames"]) - 1
    state = GAME.new(11)
    snapshots = [GAME.snapshot(state)]
    bots = [raid.greedy_bot, raid.Reference(), raid.Reference(margin=0, leash=99)]
    while GAME.result(state) is None:
        seat = GAME.to_move(state)
        GAME.apply(state, bots[seat](GAME.view(state, seat)))
        snapshots.append(GAME.snapshot(state))
    extra = [{"at": 3, "kind": "x", "text": "y"}]
    rebuilt = replay3d.record("raid", 11, ["a", "b", "c"], snapshots, extra, GAME.result(state))
    assert rebuilt["frames"] == record["frames"] and rebuilt["static"] == record["static"]
    assert rebuilt["events"] == [{"frame": 1, "kind": "x", "text": "y"}]
    page = replay3d.page(record)
    data = re.search(r'<script type="application/json" id="record">(.*?)</script>', page, re.S).group(1)
    assert json.loads(data) == json.loads(json.dumps(record))
    assert not re.search(r"https?:|//[a-z0-9-]+\.[a-z]{2,}/|\bsrc\s*=|<link\b|@import|url\(", page, re.I)
    assert "<canvas" in page and page.count("<script") == 2 and "</script>" not in replay3d.embed({"x": "</script><b>"})
    if NODE is None:
        pytest.skip("node is not installed: the page's script was not syntax-checked")
    script = tmp_path / "replay.js"
    script.write_text(replay3d.script(), encoding="utf-8")
    (tmp_path / "record.json").write_text(json.dumps(record), encoding="utf-8")
    assert subprocess.run([NODE, "--check", str(script)], capture_output=True, text=True, timeout=30).returncode == 0
    driver = tmp_path / "driver.js"
    driver.write_text(
        """
const m = require("./replay.js"), rec = JSON.parse(require("fs").readFileSync(__dirname + "/record.json", "utf8"));
const scene = m.makeScene(rec); let total = 0, bad = 0, sprites = 0, exits = 0;
for (let i = 0; i < rec.frames.length; i++) for (const only of [-1, 1]) {
  const list = m.drawList(scene, m.dynamic(scene, rec, i, 0.5), m.camera(0.7 + i / 9, 0.75, 28, [0, 3.4, 0], 900, 600),
      only);
  for (const it of list) {
    const nums = it.type === "poly" ? it.pts.flat() : it.type === "line" ? [...it.a, ...it.b] : [it.x, it.y, it.r];
    total += 1; bad += nums.every(Number.isFinite) ? 0 : 1; sprites += it.type === "sprite" ? 1 : 0;
        exits += it.text === "EXIT" ? 1 : 0;
  }
}
console.log(JSON.stringify({total, bad, sprites, exits, levels: scene.levels.length, line: m.eventLine(rec,
    rec.events[0].frame)}));
""",
        encoding="utf-8",
    )
    done = subprocess.run([NODE, str(driver)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    seen = json.loads(done.stdout)
    assert seen["bad"] == 0 and seen["total"] > 10000
    assert seen["sprites"] > 500 and seen["exits"] > 0 and seen["levels"] == 3
    assert seen["line"]


VIEWER = (
    '<!doctype html><html><head><title>v</title></head><body><canvas id="c"></canvas><script>'
    "var R=window.ARENA_RECORD,f=0;"
    "window.arenaSeek=function(n){f=n;};window.arenaState=function(){return {frame:f,agents:R.frames[f].seats.map("
    'function(s,i){return {id:i,x:s.pos[0],y:s.pos[1],z:s.pos[2],alive:s.status!=="dead"};})};};</script></body></html>'
)
LEAKY = (
    '<html><body><script src="https://cdn.example.com/lib.js"></script><img src="pic.png">'
    '<script>fetch("//evil.example.com/x")</script></body></html>'
)


def test_render_task_spec_and_check(record: dict) -> None:
    brief = render_task.spec(record)
    words = ("viewer.html", "window.ARENA_RECORD", "window.arenaSeek", "window.arenaState", '"agents"', "canvas")
    for word in words + ("No network",):
        assert word in brief, word
    assert len(brief.split()) < 1500 and json.dumps(record["frames"][-1]) not in brief
    assert render_task.check(VIEWER) == []
    problems = " | ".join(render_task.check(LEAKY))
    words = ("network URLs", "external files", "protocol-relative", "network calls", "no <canvas>", "arenaSeek")
    for word in words + ("arenaState",):
        assert word in problems, word
    extra = 'var src = "attribute vec3 p;", ns = "http://www.w3.org/2000/svg"; // a.b note\nvar R='
    shader = VIEWER.replace("var R=", extra)
    assert render_task.check(shader) == []
    assert any("bytes" in problem for problem in render_task.check(VIEWER + " " * render_task.MAX_BYTES))
    assert render_task.seek_frames(3) == [0, 1, 2]
    assert render_task.seek_frames(41)[0] == 0 and render_task.seek_frames(41)[-1] == 40
    assert len(render_task.seek_frames(41)) == render_task.SEEKS


def test_render_task_harness(record: dict, tmp_path: Path) -> None:
    page = render_task.harness(record, {"claude": VIEWER, "codex": LEAKY})
    lanes = json.loads(re.search(r'<script type="application/json" id="lanes">(.*?)</script>', page, re.S).group(1))
    found = re.search(r'<script type="application/json" id="expected">(.*?)</script>', page, re.S)
    expected = json.loads(found.group(1))
    assert [lane["lane"] for lane in lanes] == ["claude", "codex"]
    assert lanes[0]["problems"] == [] and lanes[1]["problems"]
    assert lanes[0]["bytes"] == len(VIEWER) and len({lane["token"] for lane in lanes}) == 2
    inner = lanes[0]["srcdoc"]
    assert inner.index("Content-Security-Policy") < inner.index("window.ARENA_RECORD = ")
    assert inner.index("window.ARENA_RECORD = ") < inner.index('<canvas id="c">')
    assert "default-src 'none'" in inner and inner.startswith("<!doctype html><html><head><meta")
    assert sorted(map(int, expected)) == render_task.seek_frames(len(record["frames"]))
    last = record["frames"][-1]["seats"]
    assert expected[str(len(record["frames"]) - 1)][0] == {
        "id": 0, "x": last[0]["pos"][0], "y": last[0]["pos"][1], "z": last[0]["pos"][2],
        "alive": last[0]["status"] != "dead",
    }
    assert 'sandbox", "allow-scripts"' in page and "allow-same-origin" not in page and "srcdoc" in page
    assert not re.search(r"https?:", page.replace("https://cdn.example.com/lib.js", ""))
    if NODE is None:
        pytest.skip("node is not installed: the harness scripts were not syntax-checked")
    probe = render_task.probe_script().replace("__TOKEN__", "lane0")
    probe = probe.replace("__FRAMES__", json.dumps(render_task.seek_frames(len(record["frames"]))))
    for name, text in (("probe.js", probe), ("harness.js", render_task.harness_script())):
        (tmp_path / name).write_text(text, encoding="utf-8")
        done = subprocess.run([NODE, "--check", str(tmp_path / name)], capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
    (tmp_path / "record.json").write_text(json.dumps(record), encoding="utf-8")
    (tmp_path / "expected.json").write_text(json.dumps(expected), encoding="utf-8")
    (tmp_path / "sim.js").write_text(
        """
const fs = require("fs"), rec = JSON.parse(fs.readFileSync(__dirname + "/record.json", "utf8"));
let now = 0, f = 0; const sent = [], handlers = {};
global.performance = {now: () => now};
global.window = {ARENA_RECORD: rec, parent: {postMessage: m => sent.push(m)}, addEventListener: (k,
    fn) => { handlers[k] = fn; },
  requestAnimationFrame: fn => setImmediate(() => { now += 16; fn(now); }), setTimeout: (fn,
      ms) => { if (ms < 5000) setImmediate(fn); }};
window.arenaSeek = n => { f = n; };
window.arenaState = () => ({frame: f, agents: rec.frames[f].seats.map((s, i) => ({id: i, x: s.pos[0], y: s.pos[1],
    z: s.pos[2], alive: s.status !== "dead"}))});
global.document = {getElementsByTagName: () => [1]};
eval(fs.readFileSync(__dirname + "/probe.js", "utf8"));
handlers.load();
setTimeout(() => {
  delete global.document;
  const m = require("./harness.js"), report = sent.find(x => x.type === "report");
  const expected = JSON.parse(fs.readFileSync(__dirname + "/expected.json", "utf8"));
  const whole = m.matches(expected, report.states);
  report.states[0].state.agents[0].x += 1;
  console.log(JSON.stringify({fps: report.fps, token: report.token, whole, broken: m.matches(expected,
      report.states)}));
}, 500);
""",
        encoding="utf-8",
    )
    done = subprocess.run([NODE, str(tmp_path / "sim.js")], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    seen = json.loads(done.stdout)
    count = len(expected)
    assert seen["token"] == "lane0" and seen["fps"] > 0
    assert seen["whole"] == {"good": count, "total": count} and seen["broken"] == {"good": count - 1, "total": count}
