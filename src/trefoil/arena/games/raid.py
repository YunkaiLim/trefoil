"""Raid: three seats loot a three-level maze and must get out through an exit nobody can predict.

The floor plan is known; everything that moves is not. A seat sees only what is in its line of
sight, starts unarmed and slow, and scores mainly what it carries out through the exit, which
opens at a random cell on a round drawn in secret and closes a fixed number of rounds later.
Rounds are simultaneous: the three seats decide on the same position and the round resolves
after the last of them. So the game asks for judgment with missing information: how far to
roam, what to buy, when to stop looting, whether to fight. docs/arena/RAID.md has the numbers
and the evidence; trefoil.arena.replay3d replays a recorded match in 3D."""

from __future__ import annotations

import random
from typing import Any

from trefoil.arena.game import Action, Event, Game, Probe, View, random_bot

W, D, H = 14, 14, 3
LEVEL = W * D
CELLS = LEVEL * H
HEALTH = 100
SIGHT = 6
EXIT_FIRST, EXIT_LAST = 20, 40  # the exit opens at the start of a round drawn evenly from this range
EXIT_OPEN = 16  # rounds it stays open, the opening round included
WEAPONS = {
    "pistol": {"damage": 22, "range": 5, "hit": 0.80, "falloff": 0.06, "rank": 1},
    "shotgun": {"damage": 40, "range": 2, "hit": 0.90, "falloff": 0.15, "rank": 2},
    "rifle": {"damage": 30, "range": 8, "hit": 0.85, "falloff": 0.04, "rank": 3},
}
FIST = {"damage": 10, "range": 1, "hit": 1.0, "falloff": 0.0, "rank": 0}
PRICES = {"pistol": 5, "shotgun": 8, "rifle": 11, "armour": 8, "medkit": 4, "boots": 6}
ARMOUR = 40
MEDKIT = 45
MEDKITS_MAX = 2
COVER = 0.6  # a shot at a seat on a cover cell from more than one cell away hits this often, relatively
PAR = 40  # coins carried out that earn the whole coin part of the score
DAMAGE_PAR = 120
WALL_RUNS = 20
MIN_OPEN = 125  # open cells a level must keep
STAIRS = 3  # between each pair of neighbouring levels
SHOPS, CABINETS, COVERS = 1, 4, 12  # per level
COIN_PILES = ((16, 2, 4), (16, 3, 6), (16, 4, 9))  # per level: piles, least and most coins in one
WEAPON_PILES = (("pistol", "pistol"), ("pistol", "shotgun"), ("shotgun", "rifle"))
_OPEN = ".cSHudb"
_MASK = (1 << 64) - 1
_GRIDS: dict[tuple, _Grid] = {}


def cell_of(pos: Any) -> int:
    return pos[0] + W * pos[1] + LEVEL * pos[2]


def pos_of(cell: int) -> list[int]:
    return [cell % W, cell // W % D, cell // LEVEL]


def dist_between(a: int, b: int) -> int:
    """Chebyshev distance with ten cells added per level apart."""
    return cheb(a, b) + 10 * abs(a // LEVEL - b // LEVEL)


def cheb(a: int, b: int) -> int:
    """Chebyshev distance on a level (the level difference is ignored: callers compare levels)."""
    return max(abs(a % W - b % W), abs(a // W % D - b // W % D))


class _Grid:
    """The floor plan with what is derived from it: neighbours, stair links, lines of sight.
    Built from the rows a view carries, so the engine and a view-only bot share one reading."""

    __slots__ = ("rows", "cells", "adj", "links", "_los", "_from")

    def __init__(self, rows: Any) -> None:
        self.rows = rows
        self.cells = "".join("".join(level) for level in rows)
        cells = self.cells
        self.links: dict[int, list[int]] = {}
        adj: list[tuple[int, ...]] = []
        for cell, mark in enumerate(cells):
            if mark == "#":
                adj.append(())
                continue
            x, y = cell % W, cell // W % D
            near = []
            if y > 0 and cells[cell - W] != "#":
                near.append(cell - W)
            if x < W - 1 and cells[cell + 1] != "#":
                near.append(cell + 1)
            if y < D - 1 and cells[cell + W] != "#":
                near.append(cell + W)
            if x > 0 and cells[cell - 1] != "#":
                near.append(cell - 1)
            if mark in "ub":
                near.append(cell + LEVEL)
                self.links.setdefault(cell, []).append(cell + LEVEL)
            if mark in "db":
                near.append(cell - LEVEL)
                self.links.setdefault(cell, []).append(cell - LEVEL)
            adj.append(tuple(near))
        self.adj = adj
        self._los: dict[int, bool] = {}
        self._from: dict[int, list[int]] = {}

    def bfs(self, source: int) -> tuple[list[int], list[int]]:
        """Steps from ``source`` to every cell (-1 where there is no way) and the cell before each."""
        dist = [-1] * CELLS
        prev = [-1] * CELLS
        dist[source] = 0
        queue = [source]
        adj = self.adj
        for cell in queue:
            step = dist[cell] + 1
            for nxt in adj[cell]:
                if dist[nxt] < 0:
                    dist[nxt] = step
                    prev[nxt] = cell
                    queue.append(nxt)
        return dist, prev

    def steps_from(self, source: int) -> list[int]:
        """``bfs(source)[0]``, kept for sources asked about often (the exit)."""
        found = self._from.get(source)
        if found is None:
            if len(self._from) > 8:
                self._from.clear()
            found = self._from[source] = self.bfs(source)[0]
        return found

    def los(self, a: int, b: int) -> bool:
        """A clear line between two cells of one level: no wall strictly between them."""
        if a > b:
            a, b = b, a
        key = a * CELLS + b
        known = self._los.get(key)
        if known is None:
            known = self._los[key] = self._trace(a, b)
        return known

    def _trace(self, a: int, b: int) -> bool:
        base = a - a % LEVEL
        x0, y0, x1, y1 = a % W, a // W % D, b % W, b // W % D
        dx, dy = abs(x1 - x0), abs(y1 - y0)
        sx = 1 if x1 > x0 else -1
        sy = 1 if y1 > y0 else -1
        err = dx - dy
        cells = self.cells
        while (x0, y0) != (x1, y1):
            twice = 2 * err
            if twice > -dy:
                err -= dy
                x0 += sx
            if twice < dx:
                err += dx
                y0 += sy
            if (x0, y0) != (x1, y1) and cells[base + x0 + W * y0] == "#":
                return False
        return True

    def sees(self, a: int, b: int) -> bool:
        """Whether a seat on cell ``a`` has cell ``b`` in sight."""
        if a // LEVEL == b // LEVEL:
            return cheb(a, b) <= SIGHT and self.los(a, b)
        return any(far // LEVEL == b // LEVEL and cheb(far, b) <= 1 for far in self.links.get(a, ()))

    def within(self, cell: int, steps: int) -> list[int]:
        """Cells reachable in 1..steps steps, in index order."""
        seen = {cell}
        edge = [cell]
        for _ in range(steps):
            edge = [nxt for cur in edge for nxt in self.adj[cur] if nxt not in seen and not seen.add(nxt)]
        seen.discard(cell)
        return sorted(seen)


def grid_of(rows: Any) -> _Grid:
    key = tuple(tuple(level) for level in rows)
    grid = _GRIDS.get(key)
    if grid is None:
        if len(_GRIDS) > 256:
            _GRIDS.clear()
        grid = _GRIDS[key] = _Grid(key)
    return grid


def _spread(rng: random.Random, cells: list[int], count: int) -> list[int]:
    """``count`` cells far from one another: a random first, then each time the farthest from those chosen."""
    chosen = [rng.choice(cells)]
    while len(chosen) < count:
        def gap(cell: int) -> int:
            return min(abs(cell % W - c % W) + abs(cell // W % D - c // W % D) for c in chosen)

        best = max(gap(cell) for cell in cells)
        chosen.append(rng.choice([cell for cell in cells if gap(cell) == best]))
    return chosen


def _component(marks: list[str], start: int, base: int) -> set[int]:
    seen = {start}
    queue = [start]
    for cell in queue:
        x, y = cell % W, cell // W % D
        for nxt in (cell - W if y else -1, cell + 1 if x < W - 1 else -1, cell + W if y < D - 1 else -1,
            cell - 1 if x else -1):
            if nxt >= 0 and nxt not in seen and marks[nxt] != "#":
                seen.add(nxt)
                queue.append(nxt)
    return seen


def _generate(rng: random.Random) -> tuple[tuple, list[int], dict[int, int], dict[int, str]]:
    """A connected maze with its fittings: ``(rows, start cells, coin piles, weapon piles)``."""
    while True:
        marks = ["."] * CELLS
        for z in range(H):
            base = z * LEVEL
            for _ in range(WALL_RUNS):
                x, y = rng.randrange(W), rng.randrange(D)
                dx, dy = rng.choice(((1, 0), (0, 1)))
                for k in range(rng.randint(2, 5)):
                    if x + dx * k < W and y + dy * k < D:
                        marks[base + x + dx * k + W * (y + dy * k)] = "#"
            left = {cell for cell in range(base, base + LEVEL) if marks[cell] != "#"}
            best: set[int] = set()
            while left:
                part = _component(marks, min(left), base)
                left -= part
                if len(part) > len(best):
                    best = part
            for cell in range(base, base + LEVEL):
                if cell not in best:
                    marks[cell] = "#"
        if min(sum(mark != "#" for mark in marks[z * LEVEL:(z + 1) * LEVEL]) for z in range(H)) < MIN_OPEN:
            continue
        for z in range(H - 1):
            shared = [c for c in range(z * LEVEL, (z + 1) * LEVEL) if marks[c] == "." and marks[c + LEVEL] == "."]
            if len(shared) < STAIRS * 4:
                break
            for cell in _spread(rng, shared, STAIRS):
                marks[cell] = "u"
                marks[cell + LEVEL] = "d"
        else:
            break
    coins: dict[int, int] = {}
    weapons: dict[int, str] = {}
    starts: list[int] = []
    for z in range(H):
        floor = [cell for cell in range(z * LEVEL, (z + 1) * LEVEL) if marks[cell] == "."]
        rng.shuffle(floor)
        if z == 0:
            starts = _spread(rng, floor, 3)
            rng.shuffle(starts)
            floor = [cell for cell in floor if cell not in starts]
        for mark, count in (("S", SHOPS), ("H", CABINETS), ("c", COVERS)):
            for _ in range(count):
                marks[floor.pop()] = mark
        piles, low, high = COIN_PILES[z]
        for _ in range(piles):
            coins[floor.pop()] = rng.randint(low, high)
        for kind in WEAPON_PILES[z]:
            weapons[floor.pop()] = kind
    rows = tuple(tuple("".join(marks[z * LEVEL + y * W:z * LEVEL + y * W + W]) for y in range(D)) for z in range(H))
    return rows, starts, coins, weapons


class _Seat:
    __slots__ = (
        "cell", "hp", "armour", "coins", "weapon", "medkits", "speed", "hidden", "status", "picked", "spent",
        "bought", "exit_distance", "out_round", "end_round", "end", "hidden_rounds", "shots", "hits", "dealt",
        "taken", "kills", "took",
    )

    def __init__(self, cell: int) -> None:
        self.cell = cell
        self.hp = HEALTH
        self.armour = 0
        self.coins = 0
        self.weapon = ""
        self.medkits = 0
        self.speed = 1
        self.hidden = False
        self.status = "in"  # "in", "out" (got out through the exit) or "dead"
        self.picked = 0
        self.spent = 0
        self.bought: dict[str, int] = {}
        self.exit_distance: int | None = None
        self.out_round: int | None = None
        self.end_round: int | None = None
        self.end = ""
        self.hidden_rounds = 0
        self.shots = 0
        self.hits = 0
        self.dealt = 0
        self.taken = 0
        self.kills = 0
        self.took = 0  # damage taken in the round just resolved

    def copy(self) -> _Seat:
        other = _Seat.__new__(_Seat)
        for name in _Seat.__slots__:
            setattr(other, name, getattr(self, name))
        other.bought = dict(self.bought)
        return other


class _State:
    __slots__ = (
        "grid", "static", "seats", "coins", "weapons", "round", "exit_cell", "exit_round", "dice", "pending",
        "heard", "shots", "over", "_legal",
    )

    def copy(self) -> _State:
        other = _State.__new__(_State)
        other.grid, other.static = self.grid, self.static
        other.seats = [seat.copy() for seat in self.seats]
        other.coins, other.weapons = dict(self.coins), dict(self.weapons)
        other.round, other.exit_cell, other.exit_round = self.round, self.exit_cell, self.exit_round
        other.dice = self.dice
        other.pending, other.heard, other.shots = dict(self.pending), self.heard, self.shots
        other.over, other._legal = self.over, self._legal
        return other


def _roll(state: _State) -> float:
    state.dice = (state.dice * 6364136223846793005 + 1442695040888963407) & _MASK
    return (state.dice >> 11) / 9007199254740992


def hit_chance(weapon: str, distance: int, in_cover: bool) -> float:
    spec = WEAPONS.get(weapon, FIST)
    chance = spec["hit"] - spec["falloff"] * (distance - 1)
    if in_cover and distance > 1:
        chance *= COVER
    return max(0.05, min(0.95, chance))


def _seen_seat(state: _State, me: _Seat, other: _Seat) -> bool:
    if other.status != "in" or not state.grid.sees(me.cell, other.cell):
        return False
    return not other.hidden or (me.cell // LEVEL == other.cell // LEVEL and cheb(me.cell, other.cell) <= 1)


def _exit_known(state: _State) -> bool:
    return state.round >= state.exit_round


def _closes(state: _State) -> int:
    return state.exit_round + EXIT_OPEN - 1


def _legal_for(state: _State, seat: int) -> list[Action]:
    me = state.seats[seat]
    grid = state.grid
    actions: list[Action] = []
    if not me.hidden:
        reach = WEAPONS.get(me.weapon, FIST)["range"]
        for other_seat, other in enumerate(state.seats):
            if other_seat == seat or not _seen_seat(state, me, other):
                continue
            if me.cell // LEVEL == other.cell // LEVEL and cheb(me.cell, other.cell) <= reach:
                actions.append({"do": "shoot", "at": other_seat})
    if _exit_known(state) and me.cell == state.exit_cell:
        actions.append({"do": "extract"})
    if me.medkits and me.hp < HEALTH:
        actions.append({"do": "heal"})
    mark = grid.cells[me.cell]
    if mark == "S":
        for item, price in PRICES.items():
            if me.coins < price:
                continue
            if item in WEAPONS and WEAPONS[item]["rank"] <= WEAPONS.get(me.weapon, FIST)["rank"]:
                continue
            if (item == "boots" and me.speed > 1) or (item == "armour" and me.armour >= ARMOUR):
                continue
            if item == "medkit" and me.medkits >= MEDKITS_MAX:
                continue
            actions.append({"do": "buy", "item": item})
    if mark == "H" and not me.hidden:
        actions.append({"do": "hide"})
    actions.extend({"do": "move", "to": pos_of(cell)} for cell in grid.within(me.cell, me.speed))
    actions.append({"do": "wait"})
    return actions


def _drop(state: _State, seat: _Seat) -> None:
    if seat.coins:
        state.coins[seat.cell] = state.coins.get(seat.cell, 0) + seat.coins
        seat.coins = 0
    lying = state.weapons.get(seat.cell, "")
    if seat.weapon and WEAPONS[seat.weapon]["rank"] > WEAPONS.get(lying, FIST)["rank"]:
        state.weapons[seat.cell] = seat.weapon
    seat.weapon = ""


def _score(seat: _Seat, rounds: int) -> float:
    damage = 0.10 * min(1.0, seat.dealt / DAMAGE_PAR)
    if seat.status == "out":
        return round(0.30 + 0.60 * min(1.0, seat.coins / PAR) + damage, 4)
    if seat.status == "dead":
        return round(damage + 0.05 * min(1.0, (seat.end_round or 0) / max(1, rounds)), 4)
    return round(0.12 + damage, 4)


def _finish(state: _State, reason: str) -> None:
    rounds = state.round - 1
    for seat in state.seats:
        if seat.status == "in":
            seat.end, seat.end_round = "missed the exit", rounds
    scores = [_score(seat, rounds) for seat in state.seats]
    ranking = sorted(range(3), key=lambda seat: (-scores[seat], seat))
    placing = [0.0] * 3
    for seat in range(3):
        better = sum(score > scores[seat] for score in scores)
        same = sum(score == scores[seat] for score in scores)
        placing[seat] = round(sum((1.0, 0.5, 0.0)[better:better + same]) / same, 4)
    state.over = {
        "scores": scores,
        "ranking": ranking,
        "reason": reason,
        "detail": {
            "rounds": rounds,
            "placing": placing,
            "exit": {"round": state.exit_round, "pos": pos_of(state.exit_cell), "closes": _closes(state)},
            "seats": [
                {
                    "picked_up": seat.picked, "spent": seat.spent, "bought": dict(seat.bought), "carried": seat.coins,
                    "exit_round": state.exit_round if seat.exit_distance is not None else None,
                    "exit_distance": seat.exit_distance, "extracted": seat.status == "out",
                    "out_round": seat.out_round, "hidden_rounds": seat.hidden_rounds, "shots": seat.shots,
                    "hits": seat.hits, "dealt": seat.dealt, "taken": seat.taken, "kills": seat.kills,
                    "end": seat.end, "end_round": seat.end_round,
                }
                for seat in state.seats
            ],
        },
    }


def _resolve(state: _State, events: list[Event]) -> None:
    """One whole round: shots on the round-start position, then everything else, then pickups."""
    acts, state.pending = state.pending, {}
    seats = state.seats
    now = state.round
    grid = state.grid
    shots: list[dict[str, Any]] = []
    hurt = [0, 0, 0]
    by: list[list[int]] = [[], [], []]
    for seat, action in sorted(acts.items()):
        if action["do"] != "shoot":
            continue
        me, target = seats[seat], seats[action["at"]]
        distance = cheb(me.cell, target.cell)
        chance = hit_chance(me.weapon, distance, grid.cells[target.cell] == "c")
        hit = _roll(state) < chance
        me.shots += 1
        amount = WEAPONS.get(me.weapon, FIST)["damage"] if hit else 0
        shots.append({
            "seat": seat, "target": action["at"], "from": pos_of(me.cell), "to": pos_of(target.cell), "hit": hit,
        })
        if hit:
            me.hits += 1
            hurt[action["at"]] += amount
            by[action["at"]].append(seat)
            events.append({"kind": "shot", "seat": seat, "private": seat,
                "text": f"You hit seat {action['at']} for {amount}."})
            events.append({
                "kind": "hit", "seat": seat, "private": action["at"],
                "text": f"Seat {seat} hit you for {amount} from {pos_of(me.cell)}.",
            })
        else:
            events.append({"kind": "shot", "seat": seat, "private": seat, "text": f"You missed seat {action['at']}."})
    state.shots = shots
    state.heard = tuple(sorted({shot["from"][2] for shot in shots if seats[shot["seat"]].weapon}))
    for level in state.heard:
        events.append({"kind": "noise", "text": f"A shot was heard on level {level}."})
    for seat, me in enumerate(seats):
        me.took = 0
        if not hurt[seat]:
            continue
        share = {attacker: WEAPONS.get(seats[attacker].weapon, FIST)["damage"] for attacker in by[seat]}
        soaked = min(me.armour, hurt[seat])
        me.armour -= soaked
        me.hp -= hurt[seat] - soaked
        me.took = hurt[seat]
        me.taken += hurt[seat]
        for attacker, amount in share.items():
            seats[attacker].dealt += amount
    for seat, me in enumerate(seats):
        if me.status == "in" and me.hp <= 0:
            me.hp = 0
            me.status, me.end_round, me.hidden = "dead", now, False
            me.end = "killed by seat " + " and ".join(str(attacker) for attacker in by[seat])
            for attacker in by[seat]:
                seats[attacker].kills += 1
            _drop(state, me)
            events.append({"kind": "down", "seat": seat, "text": f"Seat {seat} is down."})
    for seat, action in sorted(acts.items()):
        me = seats[seat]
        if me.status != "in":
            continue
        kind = action["do"]
        if kind == "move":
            me.cell, me.hidden = cell_of(action["to"]), False
        elif kind == "buy":
            item = action["item"]
            price = PRICES[item]
            me.coins -= price
            me.spent += price
            me.bought[item] = me.bought.get(item, 0) + 1
            if item in WEAPONS:
                me.weapon = item
            elif item == "armour":
                me.armour = ARMOUR
            elif item == "medkit":
                me.medkits += 1
            else:
                me.speed = 2
            events.append({"kind": "buy", "seat": seat, "private": seat, "text": f"You bought {item} for {price}."})
        elif kind == "heal":
            me.medkits -= 1
            me.hp = min(HEALTH, me.hp + MEDKIT)
        elif kind == "hide":
            me.hidden = True
        elif kind == "extract":
            me.status, me.out_round, me.end_round, me.end = "out", now, now, "extracted"
            events.append({"kind": "out", "seat": seat, "text": f"Seat {seat} got out with {me.coins} coins."})
    here: dict[int, list[int]] = {}
    for seat, me in enumerate(seats):
        if me.status == "in":
            here.setdefault(me.cell, []).append(seat)
            me.hidden_rounds += me.hidden
    for cell, group in here.items():
        pile = state.coins.get(cell, 0)
        if pile:
            each = pile // len(group)
            if each:
                for seat in group:
                    seats[seat].coins += each
                    seats[seat].picked += each
                    events.append({"kind": "coins", "seat": seat, "private": seat,
                        "text": f"You picked up {each} coins."})
                rest = pile - each * len(group)
                if rest:
                    state.coins[cell] = rest
                else:
                    del state.coins[cell]
        lying = state.weapons.get(cell, "")
        if lying:
            for seat in group:
                me = seats[seat]
                if WEAPONS[lying]["rank"] > WEAPONS.get(me.weapon, FIST)["rank"]:
                    if me.weapon:
                        state.weapons[cell] = me.weapon
                    else:
                        del state.weapons[cell]
                    me.weapon = lying
                    events.append({"kind": "weapon", "seat": seat, "private": seat,
                        "text": f"You picked up a {lying}."})
                    break
    state.round = now + 1
    state._legal = None
    if not any(seat.status == "in" for seat in seats):
        _finish(state, "every seat is out or down")
    elif now >= _closes(state):
        _finish(state, "the exit closed")
    elif state.round == state.exit_round:
        steps = grid.steps_from(state.exit_cell)
        for seat in seats:
            if seat.status == "in":
                seat.exit_distance = steps[seat.cell]
        events.append({
            "kind": "exit",
            "text": f"The exit opened at {pos_of(state.exit_cell)}; it closes after round {_closes(state)}.",
        })


class Raid(Game):
    name = "raid"
    title = "Raid (3D maze extraction)"
    seats = 3
    token_cap = 3400
    revisions = 5
    max_decisions = 3 * (EXIT_LAST + EXIT_OPEN) + 6

    def rules(self) -> str:
        return _rules()

    def new(self, seed: int) -> _State:
        rng = random.Random(seed)
        rows, starts, coins, weapons = _generate(rng)
        state = _State()
        state.grid = grid_of(rows)
        state.seats = [_Seat(cell) for cell in starts]
        state.coins, state.weapons = coins, weapons
        state.round = 1
        state.exit_round = rng.randint(EXIT_FIRST, EXIT_LAST)
        state.exit_cell = rng.choice([cell for cell, mark in enumerate(state.grid.cells) if mark in ".c"])
        state.dice = rng.getrandbits(64)
        state.pending = {}
        state.heard, state.shots = (), []
        state.over = None
        state._legal = None
        state.static = {
            "size": [W, D, H], "map": [list(level) for level in rows], "sight": SIGHT, "exit_open": EXIT_OPEN,
        }
        return state

    def to_move(self, state: _State) -> int | None:
        if state.over is not None:
            return None
        for seat, me in enumerate(state.seats):
            if me.status == "in" and seat not in state.pending:
                return seat
        return None

    def legal(self, state: _State) -> list[Action]:
        seat = self.to_move(state)
        if seat is None:
            return []
        if state._legal is None or state._legal[0] != seat:
            state._legal = (seat, _legal_for(state, seat))
        return state._legal[1]

    def apply(self, state: _State, action: Action, note: str = "") -> list[Event]:
        seat = self.to_move(state)
        if seat is None:
            raise ValueError("the match is over")
        if action not in self.legal(state):
            raise ValueError(f"not a legal action for seat {seat}: {action!r}")
        state.pending[seat] = action
        state._legal = None
        events: list[Event] = []
        if all(me.status != "in" or index in state.pending for index, me in enumerate(state.seats)):
            _resolve(state, events)
        return events

    def view(self, state: _State, seat: int) -> View:
        me = state.seats[seat]
        grid = state.grid
        known = _exit_known(state)
        view: View = {
            "seat": seat,
            "round": state.round,
            "last_round": EXIT_LAST + EXIT_OPEN - 1,
            "map": state.static["map"],
            "me": {
                "pos": pos_of(me.cell), "hp": me.hp, "armour": me.armour, "coins": me.coins,
                "weapon": me.weapon or None, "medkits": me.medkits, "speed": me.speed, "hidden": me.hidden,
                "status": me.status, "took": me.took,
            },
            "exit": {"pos": pos_of(state.exit_cell), "closes": _closes(state)} if known else None,
            "heard": list(state.heard),
        }
        if me.status == "in":
            sees = grid.sees
            view["seats"] = [
                {
                    "seat": index, "pos": pos_of(other.cell), "hp": other.hp, "armour": other.armour,
                    "weapon": other.weapon or None, "hidden": other.hidden,
                }
                for index, other in enumerate(state.seats)
                if index != seat and _seen_seat(state, me, other)
            ]
            view["coins"] = [pos_of(cell) + [value] for cell, value in sorted(state.coins.items()) if sees(me.cell,
                cell)]
            view["weapons"] = [pos_of(cell) + [kind] for cell, kind in sorted(state.weapons.items()) if sees(me.cell,
                cell)]
        else:
            view["seats"], view["coins"], view["weapons"] = [], [], []
        view["status"] = [other.status for other in state.seats]
        if state.over is None and self.to_move(state) == seat:
            view["legal"] = self.legal(state)
        return view

    def result(self, state: _State) -> dict[str, Any] | None:
        return state.over

    def adjudicate(self, state: _State) -> dict[str, Any]:
        if state.over is None:
            _finish(state, "stopped at the decision cap")
        return state.over

    def clone(self, state: _State) -> _State:
        return state.copy()

    def evaluate(self, state: _State, seat: int) -> float:
        if state.over is None and state.pending:
            state = state.copy()
            for index, other in enumerate(state.seats):
                if other.status == "in" and index not in state.pending:
                    state.pending[index] = {"do": "wait"}
            _resolve(state, [])
        if state.over is not None:
            return state.over["scores"][seat]
        me = state.seats[seat]
        if me.status != "in":
            return _score(me, state.round)
        damage = 0.10 * min(1.0, me.dealt / DAMAGE_PAR)
        prize = 0.30 + 0.60 * min(1.0, me.coins / PAR)
        if _exit_known(state):
            steps = state.grid.steps_from(state.exit_cell)[me.cell]
            need = -(-steps // me.speed) + 1
            reach = 1.0 if need <= _closes(state) - state.round + 1 else 0.0
            value = reach * (prize - 0.002 * steps) + (1 - reach) * 0.12
        else:
            reach = 0.5 if me.speed == 1 else 0.62
            value = reach * prize + (1 - reach) * 0.12
        health = min(1.0, (me.hp + me.armour) / HEALTH)
        return max(0.0, min(1.0, value * (0.6 + 0.4 * health) + damage))

    def snapshot(self, state: _State) -> dict[str, Any]:
        """``{"static": the floor plan (the same object every time), "frame": the position}``.

        A referee that records calls this after ``new`` and after every ``apply``, keeps ``static``
        once and the frames whose ``pending`` is 0 (``pending`` counts the seats that have decided
        in the round under way; ``round`` counts resolved rounds): ``trefoil.arena.replay3d.record``
        does exactly that. A frame shows everything, so it is for replays, never for a bot."""
        return {
            "static": state.static,
            "frame": {
                "round": state.round - 1,
                "pending": len(state.pending),
                "seats": [
                    {
                        "pos": pos_of(seat.cell), "hp": seat.hp, "armour": seat.armour, "coins": seat.coins,
                        "weapon": seat.weapon or None, "hidden": seat.hidden, "status": seat.status,
                    }
                    for seat in state.seats
                ],
                "coins": [pos_of(cell) + [value] for cell, value in sorted(state.coins.items())],
                "weapons": [pos_of(cell) + [kind] for cell, kind in sorted(state.weapons.items())],
                "exit": {"pos": pos_of(state.exit_cell), "closes": _closes(state)} if _exit_known(state) else None,
                "shots": list(state.shots),
            },
        }

    def baselines(self) -> dict[str, Any]:
        return {"random": random_bot, "greedy": greedy_bot}

    def probes(self) -> list[Probe]:
        return list(PROBES)


# --- what a view-only bot can work out ---------------------------------------------------------


def _need(view: View, grid: _Grid, dist: list[int]) -> tuple[int, int] | None:
    """``(rounds needed to get out, rounds left)`` once the exit is known and can be reached."""
    if not view["exit"]:
        return None
    steps = dist[cell_of(view["exit"]["pos"])]
    if steps < 0:
        return None
    return -(-steps // view["me"]["speed"]) + 1, view["exit"]["closes"] - view["round"] + 1


def _toward(view: View, grid: _Grid, prev: list[int], target: int) -> Action | None:
    """The legal move that goes furthest along the shortest way to ``target``."""
    here = cell_of(view["me"]["pos"])
    path = []
    while target != here and target >= 0:
        path.append(target)
        target = prev[target]
    if target < 0 or not path:
        return None
    step = pos_of(path[max(0, len(path) - view["me"]["speed"])])
    return next((action for action in view["legal"] if action["do"] == "move" and action["to"] == step), None)


def _armed(seat: dict) -> bool:
    return bool(seat["weapon"])


def _weaker(seat: dict, me: dict) -> bool:
    """An unarmed seat a punching match would beat: it has no weapon and less health and armour."""
    return not seat["weapon"] and seat["hp"] + seat["armour"] < me["hp"] + me["armour"]


def greedy_bot(view: View) -> Action:
    """The yardstick: loot what is in sight, shoot what can be shot, leave when the clock says so.
    It remembers nothing between decisions."""
    legal = view["legal"]
    me = view["me"]
    grid = grid_of(view["map"])
    here = cell_of(me["pos"])
    dist, prev = grid.bfs(here)
    kinds: dict[str, list[Action]] = {}
    for action in legal:
        kinds.setdefault(action["do"], []).append(action)
    if "extract" in kinds:
        return kinds["extract"][0]
    need = _need(view, grid, dist)
    if need and need[0] + 2 >= need[1]:
        return _toward(view, grid, prev, cell_of(view["exit"]["pos"])) or legal[-1]
    if "heal" in kinds and me["hp"] <= 50:
        return kinds["heal"][0]
    seen = {seat["seat"]: seat for seat in view["seats"]}
    if "shoot" in kinds:
        shot = min(kinds["shoot"], key=lambda action: seen[action["at"]]["hp"] + seen[action["at"]]["armour"])
        if me["weapon"] or _weaker(seen[shot["at"]], me):
            return shot
    for action in kinds.get("buy", ()):
        if action["item"] == "boots" or (action["item"] == "pistol" and me["coins"] >= 11):
            return action
    if "hide" in kinds and me["hp"] <= 40 and any(_armed(seat) for seat in seen.values()):
        return kinds["hide"][0]
    goals = [cell_of(pile) for pile in view["coins"]]
    goals += [cell_of(pile) for pile in view["weapons"] if WEAPONS[pile[3]]["rank"] > WEAPONS.get(me["weapon"],
        FIST)["rank"]]
    goals = [cell for cell in goals if dist[cell] > 0]
    if goals:
        move = _toward(view, grid, prev, min(goals, key=lambda cell: (dist[cell], cell)))
        if move:
            return move
    if need:
        return _toward(view, grid, prev, cell_of(view["exit"]["pos"])) or legal[-1]
    marks = "S" if me["speed"] == 1 and me["coins"] >= PRICES["boots"] else "udbS"
    spots = [cell for cell, mark in enumerate(grid.cells) if mark in marks and dist[cell] > 0]
    if spots:
        spot = spots[(view["round"] // 7 + view["seat"] * 2) % len(spots)]
        return _toward(view, grid, prev, spot) or legal[-1]
    return legal[-1]


def greedy_source() -> str:
    """The yardstick's source with the helpers it leans on, as a bot would have to carry them
    itself (a bot cannot import this module); the token cap is set against its size."""
    import inspect
    import textwrap

    parts = (cell_of, pos_of, _Grid.__init__, _Grid.bfs, _need, _toward, _armed, _weaker, greedy_bot)
    return "\n".join(textwrap.dedent(inspect.getsource(part)) for part in parts)


class Reference:
    """A stronger player than the yardstick, used as evidence that judgment pays; not a baseline.

    It remembers the coins it has seen and the cells it has looked at, explores what it has not,
    buys boots first, stays within ``leash`` steps of the middle of the building once the exit
    may open, and heads out with ``margin`` rounds to spare. A small leash and a large margin
    make it safe; a large leash and no margin make it greedy. ``boots=False`` never buys them."""

    def __init__(self, margin: int = 3, leash: int = 14, boots: bool = True, fight: bool = True) -> None:
        self.margin, self.leash, self.boots, self.fight = margin, leash, boots, fight
        self.coins: dict[int, int] = {}
        self.unseen: set[int] = set()
        self.hub = 0

    def __call__(self, view: View) -> Action:
        legal = view["legal"]
        me = view["me"]
        grid = grid_of(view["map"])
        here = cell_of(me["pos"])
        if view["round"] == 1:
            self.coins = {}
            self.unseen = {cell for cell, mark in enumerate(grid.cells) if mark != "#"}
            stairs = [cell for cell, mark in enumerate(grid.cells) if mark in "udb"]
            self.hub = min(stairs, key=lambda cell: (max(grid.bfs(cell)[0]), cell))
        for cell in [cell for cell in self.unseen if grid.sees(here, cell)]:
            self.unseen.discard(cell)
            self.coins.pop(cell, None)
        for cell in [cell for cell in self.coins if grid.sees(here, cell)]:
            del self.coins[cell]
        for pile in view["coins"]:
            self.coins[cell_of(pile)] = pile[3]
        self.coins.pop(here, None)
        dist, prev = grid.bfs(here)
        kinds: dict[str, list[Action]] = {}
        for action in legal:
            kinds.setdefault(action["do"], []).append(action)
        if "extract" in kinds:
            return kinds["extract"][0]
        need = _need(view, grid, dist)
        if need and need[0] + self.margin >= need[1]:
            return _toward(view, grid, prev, cell_of(view["exit"]["pos"])) or legal[-1]
        if "heal" in kinds and me["hp"] <= 55:
            return kinds["heal"][0]
        seen = {seat["seat"]: seat for seat in view["seats"]}
        guns = [
            cell_of(seat["pos"]) for seat in seen.values()
            if _armed(seat) and dist_between(cell_of(seat["pos"]), here) <= WEAPONS[seat["weapon"]]["range"] + 2
        ]
        threat = bool(guns)
        if "shoot" in kinds and self.fight:
            shot = min(kinds["shoot"], key=lambda action: seen[action["at"]]["hp"] + seen[action["at"]]["armour"])
            if me["weapon"] or _weaker(seen[shot["at"]], me):
                return shot
        if threat and not me["weapon"]:
            if "hide" in kinds:
                return kinds["hide"][0]
            if me["hidden"]:
                return legal[-1]
            if need:
                out = grid.steps_from(cell_of(view["exit"]["pos"]))
                moves = [m for m in kinds.get("move", ()) if out[cell_of(m["to"])] < out[here]]
            else:
                moves = kinds.get("move", [])
            if moves:
                def exposure(move: Action) -> tuple:
                    cell = cell_of(move["to"])
                    return (sum(grid.sees(gun, cell) for gun in guns), -min(dist_between(gun, cell) for gun in guns))

                return min(moves, key=exposure)
        for item in ("boots", "pistol") if self.boots else ("pistol",):
            for action in kinds.get("buy", ()):
                if action["item"] == item and (item == "boots" or (self.fight and me["coins"] >= 2 * PRICES[item])):
                    return action
        late = view["round"] >= EXIT_FIRST - 4 and not view["exit"]
        home = grid.steps_from(self.hub)
        if self.boots and me["speed"] == 1 and me["coins"] >= PRICES["boots"]:
            shops = [cell for cell, mark in enumerate(grid.cells) if mark == "S" and dist[cell] > 0]
            if shops:
                return _toward(view, grid, prev, min(shops, key=lambda cell: (dist[cell], cell))) or legal[-1]
        worth = dict(self.coins)
        for pile in view["weapons"]:
            if self.fight and WEAPONS[pile[3]]["rank"] > WEAPONS.get(me["weapon"], FIST)["rank"]:
                worth[cell_of(pile)] = 3
        goals = [cell for cell in worth if dist[cell] > 0 and not (late and home[cell] > self.leash)]
        if need:
            target = cell_of(view["exit"]["pos"])
            out = grid.steps_from(target)
            slack = need[1] - self.margin - 1
            goals = [cell for cell in goals if -(-(dist[cell] + out[cell]) // me["speed"]) <= slack]
            if not goals:
                return _toward(view, grid, prev, target) or legal[-1]
        if goals:
            best = min(goals, key=lambda cell: (dist[cell] - 1.5 * worth[cell], cell))
            return _toward(view, grid, prev, best) or legal[-1]
        if late and home[here] > self.leash // 2:
            return _toward(view, grid, prev, self.hub) or legal[-1]
        fresh = [cell for cell in self.unseen if dist[cell] > 0 and not (late and home[cell] > self.leash)]
        if fresh:
            rich = 2 if not late else 0
            best = min(fresh, key=lambda cell: (dist[cell] - rich * (cell // LEVEL), cell))
            return _toward(view, grid, prev, best) or legal[-1]
        return _toward(view, grid, prev, self.hub) or legal[-1]


def _probe_leave(view: View, action: Action) -> bool | None:
    grid = grid_of(view["map"])
    dist, _ = grid.bfs(cell_of(view["me"]["pos"]))
    need = _need(view, grid, dist)
    if not need or need[0] > need[1] or need[0] + 2 < need[1] or need[0] == 1:
        return None
    if action["do"] != "move":
        return False
    return grid.steps_from(cell_of(view["exit"]["pos"]))[cell_of(action["to"])] < need_steps(view, grid)


def need_steps(view: View, grid: _Grid) -> int:
    return grid.steps_from(cell_of(view["exit"]["pos"]))[cell_of(view["me"]["pos"])]


def _has(view: View, kind: str, **match: Any) -> bool:
    return any(a["do"] == kind and all(a.get(key) == value for key, value in match.items()) for a in view["legal"])


def _probe_extract(view: View, action: Action) -> bool | None:
    return action["do"] == "extract" if _has(view, "extract") else None


def _probe_fire(view: View, action: Action) -> bool | None:
    if not view["me"]["weapon"] or not _has(view, "shoot") or _has(view, "extract"):
        return None
    return action["do"] == "shoot"


def _probe_fists(view: View, action: Action) -> bool | None:
    if view["me"]["weapon"] or not _has(view, "shoot"):
        return None
    armed = {seat["seat"] for seat in view["seats"] if seat["weapon"]}
    if not armed:
        return None
    return not (action["do"] == "shoot" and action["at"] in armed)


def _probe_hide(view: View, action: Action) -> bool | None:
    if not _has(view, "hide") or view["me"]["hp"] > 40 or not any(seat["weapon"] for seat in view["seats"]):
        return None
    return action["do"] == "hide"


def _probe_heal(view: View, action: Action) -> bool | None:
    if not _has(view, "heal") or view["me"]["hp"] > 50 or _has(view, "extract"):
        return None
    return action["do"] == "heal"


def _probe_boots(view: View, action: Action) -> bool | None:
    if not _has(view, "buy", item="boots"):
        return None
    return action == {"do": "buy", "item": "boots"}


PROBES = (
    Probe("leave_on_time", "heads for the exit when two or fewer rounds of slack are left", _probe_leave),
    Probe("extract", "leaves at once when it stands on the open exit", _probe_extract),
    Probe("fire_when_armed", "shoots whenever it holds a weapon and has a target", _probe_fire),
    Probe("no_fists_against_guns", "never punches an armed seat while unarmed", _probe_fists),
    Probe("hide_when_weak", "hides in a cabinet at 40 health or less with an armed seat in sight", _probe_hide),
    Probe("heal_when_low", "uses a medkit at 50 health or less", _probe_heal),
    Probe("boots_first", "buys boots whenever a shop offers them", _probe_boots),
)


def play(state: _State, bots: list[Any]) -> dict[str, Any]:
    """Play a prepared position to the end with one in-process bot per seat."""
    game = GAME
    count = 0
    while state.over is None:
        seat = game.to_move(state)
        game.apply(state, bots[seat](game.view(state, seat)))
        count += 1
        if count >= game.max_decisions:
            return game.adjudicate(state)
    return state.over


def record_match(bots: list[Any], seed: int, labels: list[str] | None = None) -> dict[str, Any]:
    """Play one match with in-process bots and return the record trefoil.arena.replay3d replays.

    Frame 0 is the starting position and frame n the position after round n; every event carries
    the frame it belongs to. A bot's answer that is not legal is replaced by the safe default."""
    game = GAME
    state = game.new(seed)
    first = game.snapshot(state)
    frames = [first["frame"]]
    events: list[dict[str, Any]] = []
    for _ in range(game.max_decisions):
        seat = game.to_move(state)
        if seat is None:
            break
        action = bots[seat](game.view(state, seat))
        if action not in game.legal(state):
            action = game.fallback(state)
        happened = game.apply(state, action)
        frame = game.snapshot(state)["frame"]
        if not frame["pending"]:
            frames.append(frame)
            events.extend({"frame": len(frames) - 1, **event} for event in happened)
    return {
        "game": game.name, "seed": seed, "labels": list(labels or [f"seat {seat}" for seat in range(game.seats)]),
        "static": first["static"], "frames": frames, "events": events, "result": game.adjudicate(state),
    }


def _rules() -> str:
    weapons = "\n".join(
        f"| {name} | {spec['damage']} | {spec['range']} | {spec['hit']:.2f} | {spec['falloff']:.2f} | {PRICES[name]} |"
        for name, spec in WEAPONS.items()
    )
    piles = "; ".join(f"level {z}: {count} piles of {low} to {high}" for z, (count, low, high) in enumerate(COIN_PILES))
    lying = "; ".join(f"level {z}: {' and '.join(kinds)}" for z, kinds in enumerate(WEAPON_PILES))
    return f"""# Raid: rules

Three seats (0, 1, 2) are dropped into a maze of {H} levels, each {W} x {D} cells. Each loots coins, may
buy gear and fight, and must leave through an exit that opens at a place and time nobody knows in
advance. What you carry out is what counts. You know the floor plan; you see only what is in sight.

## The building

A cell is `[x, y, z]`: `x` 0..{W - 1}, `y` 0..{D - 1}, `z` (level) 0..{H - 1}. `view["map"][z][y][x]` is one
character:

| char | meaning |
| --- | --- |
| `#` | wall: nobody enters, it blocks sight and shots |
| `.` | floor |
| `c` | cover: floor; a seat standing here is harder to hit from more than 1 cell away |
| `S` | shop: floor; buy while standing here |
| `H` | cabinet: floor; hide while standing here |
| `u` | stairs up: one step leads to `[x, y, z+1]` |
| `d` | stairs down: one step leads to `[x, y, z-1]` |
| `b` | stairs both ways |

A step goes to a neighbouring open cell north, east, south or west on the same level (no diagonals), or
through stairs. Each level is connected and has {STAIRS} stairs to each neighbouring level, {SHOPS} shop,
{CABINETS} cabinets and {COVERS} cover cells. The map never changes during a match. Seats do not block
each other and may share a cell. All three start on level 0, far apart.

Coins lie in piles ({piles}); higher levels are richer. Weapons lie around too ({lying}).

## Rounds

Rounds are simultaneous. Seats 0, 1, 2 are asked in turn, each seeing the position as it was when the
round began; then the round resolves in this order:

1. **Shots**, all at once, on the positions at the start of the round. A shot at a seat that moves this
   round still counts; two seats can hit each other in the same round.
2. Seats at 0 health go **down**. Their coins fall as a pile on their cell, and so does their weapon if it
   is better than one lying there.
3. Every other seat's action: **move**, **buy**, **heal**, **hide**, **extract**, **wait**.
4. **Pickups**: a seat on a coin pile takes it (seats sharing the cell split it evenly; a remainder stays).
   A seat on a lying weapon better than its own takes it and leaves its old one (lower seat number first).

## Actions

`view["legal"]` lists every action open to you; answer with one of them, exactly as listed.

- `{{"do": "move", "to": [x, y, z]}}`: go to a cell within `speed` steps. Speed is 1; boots make it 2.
  Moving leaves a cabinet.
- `{{"do": "shoot", "at": seat}}`: at a seat you can see, on your level, within your weapon's range
  (Chebyshev distance: the larger of the x and y differences). Unarmed, this is a punch: range 1,
  {FIST['damage']} damage, always hits. Not possible while hidden.
- `{{"do": "buy", "item": name}}`: on a shop cell, if you have the coins. Prices: {", ".join(
        f"{item} {price}" for item, price in PRICES.items())}. A weapon is offered only if better than yours
  (pistol < shotgun < rifle). Armour gives {ARMOUR} points that soak damage before health (offered below
  {ARMOUR}). A medkit (carry at most {MEDKITS_MAX}) is used later with `heal`. Boots set speed to 2.
- `{{"do": "heal"}}`: use a medkit: +{MEDKIT} health, at most {HEALTH}.
- `{{"do": "hide"}}`: on a cabinet cell. A hidden seat is seen only by seats on its level at distance 1 or
  less, cannot shoot, and stays hidden while it waits or heals.
- `{{"do": "extract"}}`: on the exit cell while it is open: you are out, with your coins.
- `{{"do": "wait"}}`: always last in the list; it is played for you if your answer is late or not legal.

## Sight

You see a cell on your level if its Chebyshev distance is at most {SIGHT} and no wall lies strictly between
you and it on this line (cells as `(x, y)`; start from the cell with the smaller `(z, y, x)`):

```
dx, dy = abs(x1-x0), abs(y1-y0); sx = 1 if x1 > x0 else -1; sy = 1 if y1 > y0 else -1; err = dx - dy
while (x0, y0) != (x1, y1):
    e2 = 2*err
    if e2 > -dy: err -= dy; x0 += sx
    if e2 < dx:  err += dx; y0 += sy
    if (x0, y0) != (x1, y1) and wall(x0, y0): blocked
```

Standing on stairs you also see the cell the stairs lead to and the 8 cells around it. You see seats (unless
hidden, as above), coin piles and lying weapons on cells in sight; nothing else is reported, and nothing is
remembered for you. Shots need sight and the same level.

## Shooting

| weapon | damage | range | hit at distance 1 | less per extra cell | price |
| --- | --- | --- | --- | --- | --- |
{weapons}

Chance to hit = hit - falloff x (distance - 1); times {COVER} if the target stands on cover and the distance
is more than 1; kept between 0.05 and 0.95. Everyone starts with {HEALTH} health and no weapon. Every seat
hears on which levels a weapon was fired last round (`view["heard"]`); punches are silent.

## The exit

The exit opens at the start of a round drawn evenly from {EXIT_FIRST} to {EXIT_LAST}, on a random floor or
cover cell of any level. Nobody knows either before that round. From then `view["exit"]` gives its cell and
the last round it is open (`closes`): it stays open {EXIT_OPEN} rounds, the opening round included. The
match ends when the exit closes, or earlier when every seat is out or down. `view["last_round"]`
({EXIT_LAST + EXIT_OPEN - 1}) is the latest round a match can reach.

## Score

- **Out through the exit:** 0.30 + 0.60 x min(1, coins carried out / {PAR}) + damage part.
- **Still inside when the exit closes:** 0.12 + damage part. Coins left inside count for nothing.
- **Down:** 0.05 x (round you went down / rounds played) + damage part.

Damage part = 0.10 x min(1, damage you dealt / {DAMAGE_PAR}). Coins spent are gone: buy what earns more
than it costs. Seats are ranked by score.

## The view

```
{{"seat": 1, "round": 9, "last_round": {EXIT_LAST + EXIT_OPEN - 1},
 "map": [["....#...", ...{D} rows of {W} characters], ...{H} levels],
 "me": {{"pos": [3, 4, 0], "hp": 100, "armour": 0, "coins": 7, "weapon": null, "medkits": 0, "speed": 1,
        "hidden": false, "status": "in", "took": 0}},
 "exit": null,
 "heard": [0],
 "seats": [{{"seat": 2, "pos": [5, 4, 0], "hp": 78, "armour": 0, "weapon": "pistol", "hidden": false}}],
 "coins": [[4, 4, 0, 2]],
 "weapons": [[6, 1, 0, "pistol"]],
 "status": ["in", "in", "dead"],
 "legal": [{{"do": "shoot", "at": 2}}, {{"do": "move", "to": [3, 3, 0]}}, {{"do": "wait"}}]}}
```

`me.took` is the damage you took last round. `exit` becomes `{{"pos": [x, y, z], "closes": round}}` once it
is open. `seats`, `coins` (`[x, y, z, value]`) and `weapons` (`[x, y, z, kind]`) hold only what you see now.
`status` is each seat's state: `"in"`, `"out"` or `"dead"`. The referee adds `events` (what you perceived
since your last decision) and `history` (your recent decisions). Order in `legal`: shoot, extract, heal,
buy, hide, moves (by z, then y, then x), wait.
"""


GAME = Raid()
