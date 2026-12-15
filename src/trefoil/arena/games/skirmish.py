"""Pet skirmish: three seats, two pets each, one small board.

Perfect information and no dice: given the seed, every match replays exactly. A seat drafts
two pets, picks which two special skills each carries, places them near its corner and then
fights. Pets act in speed order; skills cost energy from a pool the seat's two pets share;
elements, terrain, statuses and stat stages multiply. A seat scores the damage it deals plus
a bonus for outlasting the others. docs/arena/SKIRMISH.md has the pets, the reasons for their
numbers and the matchup tables."""

from __future__ import annotations

import random
from itertools import combinations
from typing import Any

from trefoil.arena.game import Action, Event, Game, Probe, View, random_bot, view_rng
from trefoil.arena.games import skirmish_data as D

SIZE = D.SIZE
PETS = D.PETS
SKILLS = D.SKILLS
_DRAFT_ORDER = (0, 1, 2, 2, 1, 0)
_STATS = ("atk", "def", "spd")
_TILES = {name: [ch for row in arena["rows"] for ch in row] for name, arena in D.ARENAS.items()}
_TILE_NAMES = {"#": "block", "c": "cover", "h": "high", "w": "water"}
_SKILL_VIEW = {
    skill_id: {key: list(value) if isinstance(value, tuple) else value for key, value in skill.items() if key != "name"}
    for skill_id, skill in SKILLS.items()
}
_ARENA_VIEW = {
    name: {
        "id": name,
        "field": list(arena["field"]),
        "size": SIZE,
        "tiles": {
            label: [[i % SIZE, i // SIZE] for i, ch in enumerate(_TILES[name]) if ch == mark]
            for mark, label in _TILE_NAMES.items()
        },
    }
    for name, arena in D.ARENAS.items()
}


def chart(element: str, types: Any) -> float:
    """The element chart applied to every type of a target, multiplied."""
    row = D.CHART.get(element, {})
    mult = 1.0
    for kind in types:
        mult *= row.get(kind, 1.0)
    return mult


def type_mult(element: str, target_id: str) -> float:
    return chart(element, PETS[target_id]["types"])


def ring_level_of(x: int, y: int) -> int:
    """1 for the outer ring of cells, 2 for the next ring, 3 and more for the inside."""
    return min(x, y, SIZE - 1 - x, SIZE - 1 - y) + 1


class _Pet:
    __slots__ = (
        "id", "seat", "hp", "max", "atk", "dfn", "spd", "mv", "types", "trait", "x", "y", "skills",
        "st", "stt", "status", "guard", "thorns", "gauge", "alive",
    )

    def __init__(self, pet_id: str, seat: int) -> None:
        data = PETS[pet_id]
        self.id = pet_id
        self.seat = seat
        self.hp = self.max = data["hp"]
        self.atk = data["atk"]
        self.dfn = data["def"]
        self.spd = data["spd"]
        self.mv = data["mv"]
        self.types = data["types"]
        self.trait = data["trait"]
        self.x = self.y = -1
        self.skills: tuple[str, ...] = ()
        self.st = {"atk": 0, "def": 0, "spd": 0}
        self.stt = {"atk": 0, "def": 0, "spd": 0}
        self.status: dict[str, int] = {}
        self.guard = 0  # 1 braced, 2 guarding
        self.thorns = False
        self.gauge = data["trait"].get("head_start", 0)
        self.alive = True

    def copy(self) -> _Pet:
        other = _Pet.__new__(_Pet)
        for name in _Pet.__slots__:
            setattr(other, name, getattr(self, name))
        other.st = dict(self.st)
        other.stt = dict(self.stt)
        other.status = dict(self.status)
        return other


class _State:
    __slots__ = (
        "seed", "arena", "anchors", "nseats", "phase", "queue", "qi", "pool", "pets", "energy", "clock",
        "ring", "actor", "step", "out", "serial", "done", "cache", "points",
    )

    def copy(self) -> _State:
        other = _State.__new__(_State)
        for name in _State.__slots__:
            setattr(other, name, getattr(self, name))
        other.pool = list(self.pool)
        other.pets = [pet.copy() for pet in self.pets]
        other.energy = list(self.energy)
        other.out = list(self.out)
        other.points = list(self.points)
        other.cache = None
        return other


def _build(
    seed: int,
    arena: str,
    anchors: tuple[tuple[int, int], ...],
    teams: list[list[str]] | None = None,
    setup: bool = True,
    absent: tuple[str, ...] = (),
) -> _State:
    """A fresh state. With ``teams`` the draft is skipped; with ``setup`` False the caller
    sets skills and cells itself and then starts the battle. ``absent`` pets are not in the pool."""
    state = _State()
    state.seed = seed
    state.arena = arena
    state.anchors = anchors
    state.nseats = len(anchors)
    state.pool = [pet_id for pet_id in PETS if pet_id not in absent]
    state.pets = []
    state.energy = [D.ENERGY_START] * state.nseats
    state.clock = 0
    state.ring = 0
    state.actor = -1
    state.step = ""
    state.out = []
    state.points = [0.0] * state.nseats
    state.serial = 0
    state.done = False
    state.cache = None
    state.queue = []
    state.qi = 0
    if teams is None:
        state.queue += [("draft", seat, -1) for seat in _DRAFT_ORDER]
        order = [(seat, slot) for slot in (0, 1) for seat in range(state.nseats)]
    else:
        for seat, team in enumerate(teams):
            for pet_id in team:
                state.pets.append(_Pet(pet_id, seat))
                state.pool.remove(pet_id)
        order = [(pet.seat, index) for index, pet in enumerate(state.pets)]
    if setup:
        # slot is the seat's first or second pet after a draft, the pet's index for fixed teams
        state.queue += [("loadout", seat, slot) for seat, slot in order]
        state.queue += [("place", seat, slot) for seat, slot in order]
    state.phase = state.queue[0][0] if state.queue else "battle"
    return state


def _skill_book(state: _State) -> dict[str, dict]:
    """The numbers of every skill a view names: basics, carried skills, and the four specials
    of the pet a loadout decision is about."""
    names = [name for pet in state.pets for name in (PETS[pet.id]["basic"],) + pet.skills]
    if state.phase == "loadout" and not state.done:
        names += PETS[_queued_pet(state).id]["skills"]
    return {name: _SKILL_VIEW[name] for name in names}


def _queued_pet(state: _State) -> _Pet:
    _, seat, slot = state.queue[state.qi]
    if state.queue[0][0] == "draft":
        return [pet for pet in state.pets if pet.seat == seat][slot]
    return state.pets[slot]


def _speed(pet: _Pet) -> int:
    value = pet.spd * (1 + D.STAGE_STEP * pet.st["spd"])
    if "chill" in pet.status:
        value *= D.CHILL_SPEED
    low = pet.trait.get("low_hp_spd")
    if low and pet.hp * 3 < pet.max:
        value *= low
    return max(8, int(value))


def _forecast(pets: list[_Pet], count: int) -> list[str]:
    rows = [[pet.gauge, _speed(pet), index] for index, pet in enumerate(pets) if pet.alive]
    order: list[str] = []
    while rows and len(order) < count:
        ticks = max(0, min(-(-(D.GAUGE - row[0]) // row[1]) for row in rows))
        for row in rows:
            row[0] += row[1] * ticks
        best = max(rows, key=lambda row: (row[0], row[1], -row[2]))
        best[0] -= D.GAUGE
        order.append(pets[best[2]].id)
    return order


def _occupied(state: _State) -> dict[int, _Pet]:
    return {pet.y * SIZE + pet.x: pet for pet in state.pets if pet.alive and pet.x >= 0}


def _ally(state: _State, pet: _Pet) -> _Pet | None:
    for other in state.pets:
        if other.seat == pet.seat and other is not pet and other.alive and other.x >= 0:
            return other
    return None


def _dist(a: _Pet, b: _Pet) -> int:
    return max(abs(a.x - b.x), abs(a.y - b.y))


def _soaked(state: _State, pet: _Pet) -> bool:
    if "soaked" in pet.status:
        return True
    return _TILES[state.arena][pet.y * SIZE + pet.x] == "w" and "tide" not in pet.types and not pet.trait.get("fly")


def _reach(state: _State, pet: _Pet, skill: dict) -> int:
    reach = skill["reach"]
    if reach >= 2 and _TILES[state.arena][pet.y * SIZE + pet.x] == "h":
        reach += 1
    return reach


def _reachable(state: _State, pet: _Pet) -> list[tuple[int, int]]:
    """Cells the pet can end its move on, other than its own, sorted by row then column."""
    if "root" in pet.status:
        return []
    tiles = _TILES[state.arena]
    occupied = _occupied(state)
    fly = pet.trait.get("fly", False)
    wade = fly or "tide" in pet.types
    start = pet.y * SIZE + pet.x
    best = {start: 0}
    frontier = [start]
    while frontier:
        following = []
        for cell in frontier:
            spent = best[cell]
            x, y = cell % SIZE, cell // SIZE
            for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if not (0 <= nx < SIZE and 0 <= ny < SIZE):
                    continue
                target = ny * SIZE + nx
                tile = tiles[target]
                if not fly and (tile == "#" or target in occupied):
                    continue
                cost = spent + (2 if tile == "w" and not wade else 1)
                if cost <= pet.mv and cost < best.get(target, 99):
                    best[target] = cost
                    following.append(target)
        frontier = following
    cells = [cell for cell in best if cell != start and tiles[cell] != "#" and cell not in occupied]
    return [(cell % SIZE, cell // SIZE) for cell in sorted(cells)]


def _damage(state: _State, actor: _Pet, skill: dict, target: _Pet, share: float = 1.0) -> int:
    element = skill["el"]
    value = skill["pow"] * (actor.atk * (1 + D.STAGE_STEP * actor.st["atk"]))
    value = value / (target.dfn * (1 + D.STAGE_STEP * target.st["def"])) * D.DAMAGE_SCALE * share
    value *= type_mult(element, target.id)
    value *= actor.trait.get("boost", {}).get(element, 1.0)
    value *= target.trait.get("resist", {}).get(element, 1.0)
    if element == "volt" and _soaked(state, target):
        value *= D.SOAKED_VOLT
    versus = skill.get("vs")
    if versus and versus[0] in target.status:
        value *= versus[1]
    if "mark" in target.status:
        value *= D.MARK_HIT
    if any(kind in D.ARENAS[state.arena]["field"] for kind in target.types):
        value *= D.FIELD_TAKEN
    if _dist(actor, target) >= 2 and _TILES[state.arena][target.y * SIZE + target.x] == "c":
        value *= D.COVER_TAKEN
    partner = _ally(state, actor)
    if partner is not None and _dist(partner, target) <= 1:
        value *= D.FLANK
    friend = _ally(state, target)
    if friend is not None and _dist(friend, target) <= 1:
        value *= friend.trait.get("aura", D.LINK_TAKEN)
    if target.guard:
        value *= D.GUARD_TAKEN if target.guard == 2 else D.BRACE_TAKEN
    return max(1, int(value))


def _set_stage(pet: _Pet, change: tuple[str, int]) -> None:
    stat, delta = change
    pet.st[stat] = max(-D.STAGE_CAP, min(D.STAGE_CAP, pet.st[stat] + delta))
    pet.stt[stat] = D.STAGE_TURNS


def _hurt(state: _State, pet: _Pet, amount: int, killer: _Pet | None, events: list[Event]) -> None:
    if killer is not None and killer.seat != pet.seat:
        state.points[killer.seat] += min(amount, pet.hp) / pet.max
    pet.hp -= amount
    if pet.hp > 0:
        return
    pet.hp = 0
    pet.alive = False
    events.append({"kind": "ko", "seat": pet.seat, "text": f"{pet.id} (seat {pet.seat}) is knocked out"})
    if killer is not None and killer.alive and killer.seat != pet.seat:
        killer.hp = min(killer.max, killer.hp + int(killer.max * D.BOUNTY_HEAL))
        state.energy[killer.seat] = min(D.ENERGY_CAP, state.energy[killer.seat] + D.BOUNTY_ENERGY)
    if not any(other.alive for other in state.pets if other.seat == pet.seat):
        state.out.append((state.serial, pet.seat))
        events.append({"kind": "out", "seat": pet.seat, "text": f"seat {pet.seat} is eliminated"})


def _strike(state: _State, actor: _Pet, skill: dict, target: _Pet, share: float, events: list[Event]) -> int:
    amount = _damage(state, actor, skill, target, share)
    target.status.pop("mark", None)
    melee = _dist(actor, target) <= 1
    thorns = target.thorns and target.guard == 2
    _hurt(state, target, amount, actor, events)
    if thorns and melee and actor.alive:
        _hurt(state, actor, max(1, int(amount * D.THORNS)), target if target.alive else None, events)
    return amount


def _use(state: _State, actor: _Pet, skill_id: str, target: _Pet, events: list[Event]) -> None:
    skill = SKILLS[skill_id]
    state.energy[actor.seat] -= skill["cost"]
    kind = skill["kind"]
    label = f"{actor.id} (seat {actor.seat}) uses {skill_id}"
    if kind == "heal":
        gain = min(target.max - target.hp, int(target.max * skill["amount"]))
        target.hp += gain
        events.append({"kind": "heal", "seat": actor.seat, "text": f"{label}: {target.id} +{gain}"})
        return
    if kind in ("buff", "guard"):
        if kind == "guard":
            actor.guard = 2
            actor.thorns = bool(skill.get("thorns"))
        if "self_stage" in skill:
            _set_stage(actor, skill["self_stage"])
        events.append({"kind": kind, "seat": actor.seat, "text": label})
        return
    others = []
    if skill.get("splash") or skill.get("area"):
        others = [
            pet for pet in state.pets
            if pet.alive and pet is not target and pet.seat != actor.seat and _dist(pet, target) <= 1
        ]
    if kind == "hit":
        frozen = skill["el"] == "frost" and _soaked(state, target)
        amount = _strike(state, actor, skill, target, 1.0, events)
        text = f"{label} on {target.id} for {amount}"
        for pet in others:
            if actor.alive:
                text += f", {pet.id} {_strike(state, actor, skill, pet, skill['splash'], events)}"
        events.append({"kind": "hit", "seat": actor.seat, "text": text})
        if frozen and target.alive:
            target.status["root"] = D.STATUS_TURNS["root"]
    else:
        events.append({"kind": "hex", "seat": actor.seat, "text": f"{label} on {target.id}"})
    if not actor.alive:
        return
    for pet in [target] + (others if skill.get("area") else []):
        if not pet.alive:
            continue
        if "status" in skill:
            pet.status[skill["status"]] = D.STATUS_TURNS[skill["status"]]
        if "stage" in skill:
            _set_stage(pet, skill["stage"])
    if "self_stage" in skill:
        _set_stage(actor, skill["self_stage"])
    if "haste" in skill:
        actor.gauge += skill["haste"]
    if skill.get("push") and target.alive:
        _push(state, actor, target, events)


def _push(state: _State, actor: _Pet, target: _Pet, events: list[Event]) -> None:
    if target.trait.get("anchor"):
        return
    nx = target.x + (target.x > actor.x) - (target.x < actor.x)
    ny = target.y + (target.y > actor.y) - (target.y < actor.y)
    free = 0 <= nx < SIZE and 0 <= ny < SIZE and _TILES[state.arena][ny * SIZE + nx] != "#"
    if free and (ny * SIZE + nx) not in _occupied(state):
        target.x, target.y = nx, ny
        events.append({"kind": "push", "seat": actor.seat, "text": f"{target.id} is pushed to [{nx}, {ny}]"})
    else:
        _hurt(state, target, max(1, int(target.max * D.SLAM)), actor, events)
        events.append({"kind": "slam", "seat": actor.seat, "text": f"{target.id} is slammed, it had no room"})


def _seats_alive(state: _State) -> list[int]:
    return sorted({pet.seat for pet in state.pets if pet.alive})


def _finish_activation(state: _State, events: list[Event]) -> None:
    pet = state.pets[state.actor]
    for name in list(pet.status):
        pet.status[name] -= 1
        if pet.status[name] <= 0:
            del pet.status[name]
    for stat in _STATS:
        if pet.stt[stat]:
            pet.stt[stat] -= 1
            if not pet.stt[stat]:
                pet.st[stat] = 0
    state.clock += 1
    if state.ring < len(D.RING_AT) and state.clock >= D.RING_AT[state.ring]:
        state.ring += 1
        events.append({"kind": "ring", "text": f"ring {state.ring} is now deadly"})
    _next_activation(state, events)


def _next_activation(state: _State, events: list[Event]) -> None:
    """Advance the speed gauges to the next pet, apply what happens when its activation
    starts, and stop at its first decision (or at the end of the match)."""
    while True:
        if len(_seats_alive(state)) <= 1 or state.clock >= D.CLOCK_CAP:
            state.done = True
            state.actor = -1
            state.step = ""
            return
        rows = [(pet, _speed(pet)) for pet in state.pets if pet.alive]
        ticks = max(0, min(-(-(D.GAUGE - pet.gauge) // speed) for pet, speed in rows))
        best = None
        for index, pet in enumerate(state.pets):
            if not pet.alive:
                continue
            speed = _speed(pet)
            pet.gauge += speed * ticks
            key = (pet.gauge, speed, -index)
            if best is None or key > best[0]:
                best = (key, index)
        state.actor = best[1]
        pet = state.pets[state.actor]
        pet.gauge -= D.GAUGE
        pet.guard = 0
        pet.thorns = False
        state.energy[pet.seat] = min(D.ENERGY_CAP, state.energy[pet.seat] + 1)
        regen = pet.trait.get("regen")
        if regen:
            pet.hp = min(pet.max, pet.hp + int(pet.max * regen))
        if ring_level_of(pet.x, pet.y) <= state.ring:
            loss = max(1, int(pet.max * D.RING_LOSS))
            events.append({"kind": "ring", "seat": pet.seat, "text": f"{pet.id} loses {loss} in the ring"})
            state.serial += 1
            _hurt(state, pet, loss, None, events)
            if not pet.alive:
                state.clock += 1
                continue
        state.step = "act" if "root" in pet.status else "move"
        return


def _health(state: _State, seat: int) -> float:
    """The share of its two pets' full health a seat still has."""
    pets = [pet for pet in state.pets if pet.seat == seat]
    return sum(pet.hp for pet in pets) / max(1, sum(pet.max for pet in pets))


def _totals(state: _State) -> list[float]:
    """Each seat's points: the damage it dealt, in pet healths, plus the survival bonuses.

    Places for the bonuses run from the seats still standing down to the first seat out. One
    seat standing takes the survivor bonus; several (the clock cap, or a stopped match) share
    the bonuses of their places by the health they have left. Seats that fell on the same
    action share the bonuses of their places evenly."""
    totals = list(state.points)
    bonus = [D.SURVIVOR_POINTS, D.RUNNER_UP_POINTS] + [0.0] * state.nseats
    alive = _seats_alive(state)
    place = len(alive)
    if alive:
        whole = sum(_health(state, seat) for seat in alive) or 1.0
        for seat in alive:
            totals[seat] += sum(bonus[:place]) * _health(state, seat) / whole
    for when in sorted({when for when, _ in state.out}, reverse=True):
        group = [seat for at, seat in state.out if at == when]
        for seat in group:
            totals[seat] += sum(bonus[place:place + len(group)]) / len(group)
        place += len(group)
    return [round(value, 4) for value in totals]


def _standing(state: _State) -> list[list[int]]:
    """Seats grouped by place, best first; seats in one group share that place."""
    totals = _totals(state)
    return [
        [seat for seat in range(state.nseats) if totals[seat] == value]
        for value in sorted(set(totals), reverse=True)
    ]


def _outcome(state: _State, reason: str) -> dict[str, Any]:
    groups = _standing(state)
    scores = [0.0] * state.nseats
    place = 0
    for group in groups:
        worth = [(state.nseats - 1 - (place + k)) / max(1, state.nseats - 1) for k in range(len(group))]
        for seat in group:
            scores[seat] = round(sum(worth) / len(worth), 4)
        place += len(group)
    return {
        "scores": scores,
        "ranking": [seat for group in groups for seat in group],
        "reason": reason,
        "detail": {
            "arena": state.arena,
            "clock": state.clock,
            "teams": [[pet.id for pet in state.pets if pet.seat == seat] for seat in range(state.nseats)],
            "health": [round(_health(state, seat), 4) for seat in range(state.nseats)],
            "points": _totals(state),
            "damage": [round(value, 4) for value in state.points],
        },
    }


class Skirmish(Game):
    name = "skirmish"
    title = "Pet skirmish (宠物混战)"
    seats = 3
    token_cap = 4750  # the greedy yardstick is about 1,900 tokens; see docs/arena/SKIRMISH.md
    max_decisions = 18 + 2 * D.CLOCK_CAP + 12

    def rules(self) -> str:
        return _rules()

    def new(self, seed: int) -> _State:
        rng = random.Random(seed)
        arena = rng.choice(list(D.ARENAS))
        anchors = list(D.ANCHORS)
        rng.shuffle(anchors)
        absent = tuple(rng.sample(list(PETS), D.ABSENT))
        return _build(seed, arena, tuple(anchors), absent=absent)

    def to_move(self, state: _State) -> int | None:
        if state.done:
            return None
        if state.phase != "battle":
            return state.queue[state.qi][1]
        return state.pets[state.actor].seat

    def legal(self, state: _State) -> list[Action]:
        if state.cache is None:
            state.cache = self._legal(state)
        return state.cache

    def _legal(self, state: _State) -> list[Action]:
        if state.phase == "draft":
            return [{"type": "draft", "pet": pet_id} for pet_id in state.pool]
        if state.phase == "loadout":
            pet = _queued_pet(state)
            return [
                {"type": "loadout", "pet": pet.id, "skills": list(pair)}
                for pair in combinations(PETS[pet.id]["skills"], 2)
            ]
        if state.phase == "place":
            pet = _queued_pet(state)
            ax, ay = state.anchors[pet.seat]
            occupied = _occupied(state)
            tiles = _TILES[state.arena]
            return [
                {"type": "place", "pet": pet.id, "at": [x, y]}
                for y in range(ay - 1, ay + 2)
                for x in range(ax - 1, ax + 2)
                if tiles[y * SIZE + x] != "#" and (y * SIZE + x) not in occupied
            ]
        pet = state.pets[state.actor]
        if state.step == "move":
            cells = [{"type": "move", "pet": pet.id, "to": [x, y]} for x, y in _reachable(state, pet)]
            return cells + [{"type": "move", "pet": pet.id, "to": [pet.x, pet.y]}]
        actions: list[Action] = []
        energy = state.energy[pet.seat]
        for skill_id in (PETS[pet.id]["basic"],) + pet.skills:
            skill = SKILLS[skill_id]
            if skill["cost"] > energy:
                continue
            kind = skill["kind"]
            if kind in ("buff", "guard"):
                actions.append({"type": "act", "pet": pet.id, "skill": skill_id, "target": pet.id})
                continue
            reach = _reach(state, pet, skill)
            for other in state.pets:
                if not other.alive or _dist(pet, other) > reach:
                    continue
                if (kind == "heal") == (other.seat == pet.seat) and (kind != "heal" or other.hp < other.max):
                    actions.append({"type": "act", "pet": pet.id, "skill": skill_id, "target": other.id})
        return actions + [{"type": "brace", "pet": pet.id}, {"type": "wait", "pet": pet.id}]

    def apply(self, state: _State, action: Action, note: str = "") -> list[Event]:
        events: list[Event] = []
        state.cache = None
        state.serial += 1
        kind = action["type"]
        if state.phase != "battle":
            seat = state.queue[state.qi][1]
            if kind == "draft":
                state.pool.remove(action["pet"])
                state.pets.append(_Pet(action["pet"], seat))
                events.append({"kind": "draft", "seat": seat, "text": f"seat {seat} drafts {action['pet']}"})
            elif kind == "loadout":
                _queued_pet(state).skills = tuple(action["skills"])
                text = f"{action['pet']} (seat {seat}) carries {', '.join(action['skills'])}"
                events.append({"kind": "loadout", "seat": seat, "text": text})
            else:
                pet = _queued_pet(state)
                pet.x, pet.y = action["at"]
                text = f"{pet.id} (seat {seat}) starts at {action['at']}"
                events.append({"kind": "place", "seat": seat, "text": text})
            state.qi += 1
            if state.qi < len(state.queue):
                state.phase = state.queue[state.qi][0]
            else:
                state.phase = "battle"
                _next_activation(state, events)
            return events
        pet = state.pets[state.actor]
        if kind == "move":
            x, y = action["to"]
            if (x, y) != (pet.x, pet.y):
                pet.x, pet.y = x, y
                text = f"{pet.id} (seat {pet.seat}) moves to [{x}, {y}]"
                events.append({"kind": "move", "seat": pet.seat, "text": text})
            state.step = "act"
            return events
        if kind == "act":
            target = next(other for other in state.pets if other.id == action["target"])
            _use(state, pet, action["skill"], target, events)
        elif kind == "brace":
            pet.guard = 1
            events.append({"kind": "brace", "seat": pet.seat, "text": f"{pet.id} (seat {pet.seat}) braces"})
        else:
            state.energy[pet.seat] = min(D.ENERGY_CAP, state.energy[pet.seat] + 1)
            events.append({"kind": "wait", "seat": pet.seat, "text": f"{pet.id} (seat {pet.seat}) waits"})
        _finish_activation(state, events)
        return events

    def view(self, state: _State, seat: int) -> View:
        view: View = {
            "seat": seat,
            "phase": "over" if state.done else state.phase,
            "arena": _ARENA_VIEW[state.arena],
            "anchors": [list(anchor) for anchor in state.anchors],
            "clock": state.clock,
            "cap": D.CLOCK_CAP,
            "ring": {"level": state.ring, "next_at": D.RING_AT[state.ring] if state.ring < len(D.RING_AT) else None},
            "energy": list(state.energy),
            "pets": [
                {
                    "id": pet.id, "seat": pet.seat, "alive": pet.alive, "hp": pet.hp, "max": pet.max,
                    "pos": [pet.x, pet.y] if pet.x >= 0 else None, "types": list(pet.types),
                    "atk": pet.atk, "def": pet.dfn, "mv": pet.mv, "trait": pet.trait,
                    "basic": PETS[pet.id]["basic"], "skills": list(pet.skills),
                    "stages": dict(pet.st), "status": dict(pet.status), "guard": pet.guard,
                    "gauge": pet.gauge, "speed": _speed(pet),
                }
                for pet in state.pets
            ],
            "skills": _skill_book(state),
            "pool": list(state.pool) if state.phase == "draft" else [],
            "order": _forecast(state.pets, 6) if state.phase == "battle" and not state.done else [],
        }
        if state.phase == "battle" and not state.done:
            view["active"] = state.pets[state.actor].id
            view["step"] = state.step
        if self.to_move(state) == seat:
            view["legal"] = self.legal(state)
        return view

    def result(self, state: _State) -> dict[str, Any] | None:
        if not state.done:
            return None
        if len(_seats_alive(state)) <= 1:
            return _outcome(state, "last seat standing")
        return _outcome(state, f"clock cap of {D.CLOCK_CAP} activations: decided on remaining health")

    def adjudicate(self, state: _State) -> dict[str, Any]:
        return self.result(state) or _outcome(state, "stopped by the referee: decided on remaining health")

    def clone(self, state: _State) -> _State:
        return state.copy()

    def evaluate(self, state: _State, seat: int) -> float:
        if state.done:
            return _outcome(state, "")["scores"][seat]
        if state.phase != "battle":
            return 0.5
        totals = _totals(state)
        strength = [0.2 + totals[other] + 1.5 * _health(state, other) for other in range(state.nseats)]
        mine = strength[seat]
        others = [other for other in range(state.nseats) if other != seat]
        return sum(mine / (mine + strength[other]) for other in others) / len(others)

    def baselines(self) -> dict[str, Any]:
        return {"random": random_bot, "greedy": greedy_bot}

    def probes(self) -> list[Probe]:
        return PROBES


# --- the greedy yardstick: works from a view and the public tables only -------------------


def _cheb(a: list[int], b: list[int]) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]))


def _tile(view: View, cell: list[int]) -> str:
    return _TILES[view["arena"]["id"]][cell[1] * SIZE + cell[0]]


def _estimate(view: View, actor: dict, skill_id: str, target: dict, cell: list[int]) -> float:
    """Roughly the damage ``skill_id`` does from ``cell``; 0 when out of reach or unaffordable."""
    skill = view["skills"][skill_id]
    if skill["kind"] != "hit" or skill["cost"] > view["energy"][actor["seat"]]:
        return 0.0
    reach = skill["reach"] + (1 if skill["reach"] >= 2 and _tile(view, cell) == "h" else 0)
    if _cheb(cell, target["pos"]) > reach:
        return 0.0
    element = skill["el"]
    value = skill["pow"] * actor["atk"] * (1 + D.STAGE_STEP * actor["stages"]["atk"])
    value = value / (target["def"] * (1 + D.STAGE_STEP * target["stages"]["def"])) * D.DAMAGE_SCALE
    value *= chart(element, target["types"]) * actor["trait"].get("boost", {}).get(element, 1.0)
    value *= target["trait"].get("resist", {}).get(element, 1.0)
    if element == "volt" and "soaked" in target["status"]:
        value *= D.SOAKED_VOLT
    if "vs" in skill and skill["vs"][0] in target["status"]:
        value *= skill["vs"][1]
    if "mark" in target["status"]:
        value *= D.MARK_HIT
    if any(kind in view["arena"]["field"] for kind in target["types"]):
        value *= D.FIELD_TAKEN
    if target["guard"]:
        value *= D.GUARD_TAKEN if target["guard"] == 2 else D.BRACE_TAKEN
    return value


def _hit_value(view: View, actor: dict, skill_id: str, target: dict, cell: list[int]) -> float:
    damage = _estimate(view, actor, skill_id, target, cell)
    if damage <= 0:
        return 0.0
    skill = view["skills"][skill_id]
    share = 100.0 * min(damage, target["hp"]) / target["max"]  # points are damage in target healths
    value = share + (40 if damage >= target["hp"] else 0) - 2.5 * skill["cost"]
    if "status" in skill and skill["status"] not in target["status"]:
        value += 5
    if skill.get("splash"):
        value += 6
    return value


def _best_hit(view: View, actor: dict, cell: list[int]) -> float:
    foes = [pet for pet in view["pets"] if pet["alive"] and pet["seat"] != actor["seat"]]
    skills = [actor["basic"]] + actor["skills"]
    return max((_hit_value(view, actor, skill, foe, cell) for skill in skills for foe in foes), default=0.0)


def _act_value(view: View, actor: dict, action: Action) -> float:
    if action["type"] == "wait":
        return 1.0
    if action["type"] == "brace":
        return 2.0
    skill = view["skills"][action["skill"]]
    target = next(pet for pet in view["pets"] if pet["id"] == action["target"])
    kind = skill["kind"]
    if kind == "hit":
        return 3 + _hit_value(view, actor, action["skill"], target, actor["pos"])
    if kind == "heal":
        missing = target["max"] - target["hp"]
        return min(missing, target["max"] * skill["amount"]) * 0.9 if missing * 3 > target["max"] else 0.0
    if kind == "hex":
        fresh = skill.get("status") not in target["status"]
        room = "stage" not in skill or abs(target["stages"][skill["stage"][0]]) < D.STAGE_CAP
        return 14.0 if fresh and room else 0.0
    if kind == "guard":
        return 12.0 if actor["hp"] * 2 < actor["max"] else 2.5
    stat = skill["self_stage"][0]
    return 9.0 if actor["stages"][stat] < D.STAGE_CAP else 0.0


def _move_value(view: View, actor: dict, cell: list[int]) -> float:
    foes = [pet for pet in view["pets"] if pet["alive"] and pet["seat"] != actor["seat"]]
    value = _best_hit(view, actor, cell)
    if value <= 0 and foes:
        value = -2.0 * min(_cheb(cell, foe["pos"]) for foe in foes)
    ring = view["ring"]
    level = ring_level_of(cell[0], cell[1])
    if level <= ring["level"]:
        value -= 45
    elif ring["next_at"] is not None and level == ring["level"] + 1 and ring["next_at"] - view["clock"] <= 6:
        value -= 12
    tile = _tile(view, cell)
    if tile in "ch":
        value += 3
    elif tile == "w" and "tide" not in actor["types"]:
        value -= 3
    for foe in foes:  # stay out of the reach of what hits hard, more so when frail
        threat = foe["mv"] + max(view["skills"][skill]["reach"] for skill in foe["skills"])
        if _cheb(cell, foe["pos"]) <= threat:
            value -= 5.0 * foe["atk"] / actor["def"]
    return value


def _hit_skills(pet_id: str) -> list[str]:
    return [skill for skill in PETS[pet_id]["skills"] if SKILLS[skill]["kind"] == "hit"]


def _draft_value(view: View, pet_id: str) -> float:
    data = PETS[pet_id]
    value = (data["hp"] / 2 + data["atk"] + data["def"] + data["spd"]) / 40
    if any(kind in view["arena"]["field"] for kind in data["types"]):
        value += 1.0
    for foe in view["pets"]:
        if foe["seat"] == view["seat"]:
            continue
        mine = max(type_mult(SKILLS[skill]["el"], foe["id"]) for skill in _hit_skills(pet_id))
        theirs = max(type_mult(SKILLS[skill]["el"], pet_id) for skill in _hit_skills(foe["id"]))
        value += 4 * (mine - theirs)
    return value


def _loadout_value(view: View, action: Action) -> float:
    foes = [pet["types"] for pet in view["pets"] if pet["seat"] != view["seat"]]
    value = 0.0
    for skill_id in action["skills"]:
        skill = view["skills"][skill_id]
        if skill["kind"] == "hit":
            spread = sum(chart(skill["el"], types) for types in foes) / len(foes) if foes else 1.0
            value += skill["pow"] * spread * (1 + 0.08 * skill["reach"]) / (1 + 0.12 * skill["cost"])
        else:
            value += 44
    if sum(view["skills"][skill_id]["cost"] for skill_id in action["skills"]) >= 6:
        value -= 15
    return value


def _place_value(view: View, action: Action) -> float:
    cell = action["at"]
    skills = next(pet for pet in view["pets"] if pet["id"] == action["pet"])["skills"]
    ranged = max(view["skills"][skill]["reach"] for skill in skills) >= 3
    middle = _cheb(cell, [SIZE // 2, SIZE // 2])
    value = float(middle if ranged else -middle)
    if _tile(view, cell) in "ch":
        value += 1.5
    for pet in view["pets"]:
        if pet["seat"] == view["seat"] and pet["pos"] and _cheb(cell, pet["pos"]) <= 1:
            value += 1
    return value


def greedy_bot(view: View) -> Action:
    """The second yardstick: the best-looking action one step ahead, no search."""
    legal = view["legal"]
    phase = view["phase"]
    if phase == "draft":  # a little chance, fixed by the view, so that its teams differ from match to match
        rng = view_rng(view)
        return max(legal, key=lambda action: _draft_value(view, action["pet"]) + 3.0 * rng.random())
    if phase == "loadout":
        return max(legal, key=lambda action: _loadout_value(view, action))
    if phase == "place":
        return max(legal, key=lambda action: _place_value(view, action))
    actor = next(pet for pet in view["pets"] if pet["id"] == view["active"])
    if view["step"] == "move":
        return max(reversed(legal), key=lambda action: _move_value(view, actor, action["to"]))
    return max(legal, key=lambda action: _act_value(view, actor, action))


# --- habits a bot's author may claim, checked from (view, action) -------------------------


def _pet(view: View, pet_id: str) -> dict:
    return next(pet for pet in view["pets"] if pet["id"] == pet_id)


def _hits(view: View) -> list[Action]:
    return [a for a in view.get("legal", []) if a["type"] == "act" and SKILLS[a["skill"]]["kind"] == "hit"]


def _probe_super(view: View, action: Action) -> bool | None:
    strong = [a for a in _hits(view) if type_mult(SKILLS[a["skill"]]["el"], a["target"]) > 1.0]
    if view.get("step") != "act" or not strong:
        return None
    return action in strong


def _probe_focus(view: View, action: Action) -> bool | None:
    targets = {a["target"] for a in _hits(view)}
    if view.get("step") != "act" or len(targets) < 2:
        return None
    lowest = min(_pet(view, target)["hp"] for target in targets)
    return action.get("type") == "act" and action in _hits(view) and _pet(view, action["target"])["hp"] == lowest


def _probe_ring(view: View, action: Action) -> bool | None:
    if view.get("step") != "move":
        return None
    ring = view["ring"]
    soon = ring["next_at"] is not None and ring["next_at"] - view["clock"] <= 6
    deadly = ring["level"] + (1 if soon else 0)
    levels = [ring_level_of(a["to"][0], a["to"][1]) for a in view["legal"]]
    if deadly == 0 or all(level <= deadly for level in levels) or all(level > deadly for level in levels):
        return None
    return ring_level_of(action["to"][0], action["to"][1]) > deadly


def _probe_together(view: View, action: Action) -> bool | None:
    if view.get("step") != "move":
        return None
    me = _pet(view, view["active"])
    ally = [pet for pet in view["pets"] if pet["seat"] == me["seat"] and pet["id"] != me["id"] and pet["alive"]]
    if not ally:
        return None
    near = [_cheb(a["to"], ally[0]["pos"]) <= 1 for a in view["legal"]]
    if all(near) or not any(near):
        return None
    return _cheb(action["to"], ally[0]["pos"]) <= 1


def _probe_cover(view: View, action: Action) -> bool | None:
    if view.get("step") != "move" or not any(_tile(view, a["to"]) in "ch" for a in view["legal"]):
        return None
    return _tile(view, action["to"]) in "ch"


def _probe_big(view: View, action: Action) -> bool | None:
    big = [a for a in _hits(view) if SKILLS[a["skill"]]["cost"] >= 3]
    if view.get("step") != "act" or not big:
        return None
    return action in big


def _combo(view: View, action: Action) -> bool:
    skill = SKILLS[action["skill"]]
    status = _pet(view, action["target"])["status"]
    if "mark" in status or (skill["el"] in ("volt", "frost") and "soaked" in status):
        return True
    return "vs" in skill and skill["vs"][0] in status


def _probe_combo(view: View, action: Action) -> bool | None:
    ready = [a for a in _hits(view) if _combo(view, a)]
    if view.get("step") != "act" or not ready:
        return None
    return action in ready


PROBES = [
    Probe("super_effective", "uses a skill whose element is strong against its target when it can", _probe_super),
    Probe("focus_lowest", "attacks the enemy pet with the least health among those it can hit", _probe_focus),
    Probe("avoid_ring", "ends its move outside the deadly ring, and outside a ring about to turn deadly", _probe_ring),
    Probe("stay_together", "ends its move next to its own other pet when it can", _probe_together),
    Probe("take_cover", "ends its move on cover or high ground when one is in range", _probe_cover),
    Probe("spend_big", "uses a skill that costs 3 energy when it can afford one and has a target", _probe_big),
    Probe(
        "combo",
        "hits a target whose status the skill exploits (mark, soaked for volt or frost, a skill's own bonus)",
        _probe_combo,
    ),
]


# --- helpers for the balance tables and tests ---------------------------------------------


def play(state: _State, bots: list[Any], game: Game | None = None) -> dict[str, Any]:
    """Play a state to the end with one bot per seat; returns the result."""
    game = game or GAME
    while True:
        seat = game.to_move(state)
        if seat is None:
            return game.result(state)
        game.apply(state, bots[seat](game.view(state, seat)))


def duel_state(left: str, right: str, arena: str, cells: tuple[int, int] = (0, 0)) -> _State:
    """One pet against one pet, at the two top anchors, for the matchup table. Each side's
    loadout is chosen by the greedy yardstick; ``cells`` picks each side's start cell from a
    front, middle and back cell of its zone."""
    state = _build(0, arena, D.ANCHORS[:2], teams=[[left], [right]], setup=False)
    spots = (((2, 1), (1, 1), (0, 1)), ((4, 1), (5, 1), (6, 1)))
    for seat, pet in enumerate(state.pets):
        view = {
            "seat": seat,
            "pets": [{"id": other.id, "seat": other.seat, "types": other.types} for other in state.pets],
            "skills": _SKILL_VIEW,
        }
        options = [
            {"type": "loadout", "pet": pet.id, "skills": list(pair)} for pair in combinations(PETS[pet.id]["skills"], 2)
        ]
        pet.skills = tuple(max(options, key=lambda action: _loadout_value(view, action))["skills"])
        pet.x, pet.y = spots[seat][cells[seat]]
    state.phase = "battle"
    _next_activation(state, [])
    return state


def team_state(seed: int, teams: list[list[str]]) -> _State:
    """A three-seat match with the teams given instead of drafted (arena and corners by seed)."""
    fresh = GAME.new(seed)
    return _build(seed, fresh.arena, fresh.anchors, teams=teams)


def matchups(cells: int = 3) -> dict[str, dict[str, float]]:
    """The one-on-one table: table[a][b] is a's mean score against b, greedy against greedy, over
    every arena, ``cells`` x ``cells`` start cells and both sides."""
    table: dict[str, dict[str, float]] = {pet_id: {} for pet_id in PETS}
    for left, right in combinations(PETS, 2):
        total, games = 0.0, 0
        for arena in D.ARENAS:
            for mine in range(cells):
                for theirs in range(cells):
                    total += play(duel_state(left, right, arena, (mine, theirs)), [greedy_bot] * 2)["scores"][0]
                    total += play(duel_state(right, left, arena, (theirs, mine)), [greedy_bot] * 2)["scores"][1]
                    games += 2
        table[left][right] = total / games
        table[right][left] = 1 - total / games
    return table


def trio_scores(splits: int, seed: int = 0) -> tuple[dict[str, float], list[float]]:
    """Three-seat greedy matches over random teams: each pet's mean score when it is on a team,
    and the mean score of each seat. Every split of six pets is played in its three rotations."""
    rng = random.Random(12345 + seed)
    total = dict.fromkeys(PETS, 0.0)
    count = dict.fromkeys(PETS, 0)
    seats = [0.0, 0.0, 0.0]
    for index in range(splits):
        picks = rng.sample(list(PETS), 6)
        base = [picks[0:2], picks[2:4], picks[4:6]]
        for turn in range(3):
            teams = base[turn:] + base[:turn]
            scores = play(team_state(seed + index, teams), [greedy_bot] * 3)["scores"]
            for seat, team in enumerate(teams):
                seats[seat] += scores[seat]
                for pet_id in team:
                    total[pet_id] += scores[seat]
                    count[pet_id] += 1
    return {pet_id: total[pet_id] / max(1, count[pet_id]) for pet_id in PETS}, [value / (3 * splits) for value in seats]


def _effects(skill: dict) -> str:
    notes = []
    if skill["kind"] == "heal":
        notes.append(f"heals {skill['amount']:.0%} of max health")
    if skill.get("thorns"):
        notes.append("thorns")
    if "status" in skill:
        notes.append(skill["status"] + (" on the target and on other enemies next to it" if skill.get("area") else ""))
    if "stage" in skill:
        notes.append(f"target {skill['stage'][0]} {skill['stage'][1]:+d}")
    if "self_stage" in skill:
        notes.append(f"own {skill['self_stage'][0]} {skill['self_stage'][1]:+d}")
    if "splash" in skill:
        notes.append(f"splash x{skill['splash']}")
    if "push" in skill:
        notes.append("push")
    if "vs" in skill:
        notes.append(f"x{skill['vs'][1]} against a target with {skill['vs'][0]}")
    if "haste" in skill:
        notes.append(f"own gauge +{skill['haste']}")
    return "; ".join(notes) or "-"


def _trait(trait: dict) -> str:
    notes = [f"its {el} skills x{mult}" for el, mult in trait.get("boost", {}).items()]
    notes += [f"takes x{mult} from {el}" for el, mult in trait.get("resist", {}).items()]
    if trait.get("anchor"):
        notes.append("cannot be pushed or slammed")
    if trait.get("fly"):
        notes.append("flies: crosses blocks and pets, water costs 1 and does not soak it")
    if "head_start" in trait:
        notes.append(f"gauge starts at {trait['head_start']}")
    if "low_hp_spd" in trait:
        notes.append(f"speed x{trait['low_hp_spd']} while below a third of its max health")
    if "aura" in trait:
        notes.append(f"its ally's link is x{trait['aura']} instead of x{D.LINK_TAKEN}")
    if "regen" in trait:
        notes.append(f"heals {trait['regen']:.0%} of max health when its activation starts")
    return "; ".join(notes)


def _skill_row(skill_id: str) -> str:
    skill = SKILLS[skill_id]
    power = skill.get("pow", "-")
    return (
        f"| {skill_id} {skill['name']} | {skill['kind']} | {skill['el'] or '-'} | {power} | {skill['reach']} "
        f"| {skill['cost']} | {_effects(skill)} |"
    )


def _rules() -> str:
    first, second = D.RING_AT
    turns = D.STATUS_TURNS
    chart_rows = "\n".join(
        f"- {element}: " + ", ".join(f"{kind} x{mult}" for kind, mult in row.items())
        for element, row in D.CHART.items()
    )
    pet_rows = "\n".join(
        f"| {pet_id} {pet['name']} | {'/'.join(pet['types'])} | {pet['hp']} | {pet['atk']} | {pet['def']} "
        f"| {pet['spd']} | {pet['mv']} | {_trait(pet['trait'])} |"
        for pet_id, pet in PETS.items()
    )
    skill_rows = "\n".join(
        "\n".join(_skill_row(skill_id) for skill_id in (pet["basic"],) + pet["skills"]) for pet in PETS.values()
    )
    arena_rows = "\n\n".join(
        f"{name} {arena['name']}, field: {', '.join(arena['field']) or 'none'}\n" + "\n".join(arena["rows"])
        for name, arena in D.ARENAS.items()
    )
    anchors = ", ".join(str(list(anchor)) for anchor in D.ANCHORS)
    return f"""# Pet skirmish (宠物混战)

Three seats, two pets each, one {SIZE}x{SIZE} board. Nothing is hidden and there are no dice: the same
seed and the same actions always give the same match. You score by hurting enemy pets and by
outlasting the other two seats. Every action is one JSON object copied from `legal`.

## Board

A cell is `[x, y]`: x 0..{SIZE - 1} left to right, y 0..{SIZE - 1} top to bottom. Distance, reach and
"next to" all mean Chebyshev distance max(|dx|, |dy|), so a diagonal neighbour is at distance 1.
Walking is in four directions. The seed picks one of four arenas and which anchor ({anchors})
each seat starts at.

Tiles: `#` block, no pet stands there. `c` cover, a pet on it takes x{D.COVER_TAKEN} from an attacker
2 or more cells away. `h` high ground, a skill with reach 2 or more used from it has +1 reach.
`w` water, entering it costs 2 movement and a pet standing in it counts as soaked; neither
holds for a tide pet or a flier. Field: a pet with a type in the arena's field list takes
x{D.FIELD_TAKEN} from every hit.

Rows top (y = 0) to bottom:

```
{arena_rows}
```

## Flow

1. Draft. The seed leaves {D.ABSENT} of the ten pets out; `pool` shows the rest. Seats pick one pet at
   a time in the order 0, 1, 2, 2, 1, 0; no pet is picked twice.
2. Loadout. For each pet its seat chooses 2 of its 4 special skills. The basic skill (the first
   one listed for a pet) is always carried. Order: the first pets of seats 0, 1, 2, then the second.
3. Place. Same order: each pet goes on a free cell that is not a block, at distance 1 or less
   from its seat's anchor.
4. Battle, until at most one seat has a pet left or the clock reaches {D.CLOCK_CAP}.

## Turn order and an activation

Each pet has a gauge that starts at 0. To find who acts, every living pet gains speed x t for
the smallest whole t >= 0 that brings some pet to {D.GAUGE}; the pet with the highest gauge acts
(ties: higher speed, then earlier in `pets`) and pays {D.GAUGE}. Speed is spd x (1 + {D.STAGE_STEP} x spd
stage), x{D.CHILL_SPEED} when chilled, times its trait if one applies, rounded down, at least 8. `order`
lists the next activations if nothing changes.

An activation, in order:

- Start: its guard or brace ends; its seat gains 1 energy; a healing trait heals; if it stands
  in a deadly ring cell it loses {D.RING_LOSS:.0%} of its max health (this can knock it out).
- Move decision: end on its own cell (the last option) or on any free cell it can walk to with
  `mv` steps. It cannot walk through blocks or pets. A rooted pet gets no move decision.
- Act decision: one skill on one target, or `brace` (damage taken x{D.BRACE_TAKEN} until its next
  activation), or `wait` (its seat gains 1 more energy; the last option).
- End: each of its statuses counts down by 1, its stage timers count down, the clock rises by 1.

## Energy

A seat has one pool for both pets: {D.ENERGY_START} at the start, +1 when one of its pets starts an
activation, +1 for `wait`, +{D.BOUNTY_ENERGY} when one of its pets knocks out an enemy, never above {D.ENERGY_CAP}.
A skill costs its `cost` when used and is only legal when the pool covers it.

## Skills and damage

Kinds: `hit` targets an enemy pet within reach; `hex` does the same without damage; `heal`
targets one of your own pets within reach (the user too) that is below max health; `buff` and
`guard` target the user. A `guard` skill makes damage taken x{D.GUARD_TAKEN} until the user's next
activation; with thorns, an attacker within distance 1 also takes {D.THORNS:.0%} of the damage it deals.

damage = floor(pow x ATK / DEF x {D.DAMAGE_SCALE} x every multiplier below that applies), at least 1.
ATK = attacker atk x (1 + {D.STAGE_STEP} x its atk stage), DEF = target def x (1 + {D.STAGE_STEP} x its def stage).

- the element chart, once for each type of the target (pairs not listed are x1):
{chart_rows}
- the attacker's trait (its own element) and the target's trait (elements it resists)
- x{D.SOAKED_VOLT} for a volt skill on a soaked target
- the skill's own bonus against a status, when the target has it
- x{D.MARK_HIT} when the target is marked; the hit removes the mark
- x{D.FIELD_TAKEN} field and x{D.COVER_TAKEN} cover, as under Board
- x{D.FLANK} flank: the attacker's other pet is next to the target
- x{D.LINK_TAKEN} link: the target's other pet is next to the target
- x{D.GUARD_TAKEN} when the target guards, x{D.BRACE_TAKEN} when it braces
- the splash share, for a splash target

Statuses, counted in the afflicted pet's own activations: soaked {turns['soaked']} (volt hits x{D.SOAKED_VOLT}; a frost
hit on a soaked pet also roots it), chill {turns['chill']} (speed x{D.CHILL_SPEED}), root {turns['root']} (no move
decision), mark {turns['mark']}. Applying a status again resets its count.

Stages: atk, def and spd each run from -{D.STAGE_CAP} to +{D.STAGE_CAP}, {D.STAGE_STEP:.0%} a step. A stat's stage
returns to 0 once the pet has ended {D.STAGE_TURNS} activations after the latest change to that stat.

Splash: every other enemy pet next to the target (of either enemy seat) takes the hit at the
splash share, with its own multipliers; the skill's status goes to the main target only.
Push: after the hit the target moves one cell straight away from the attacker; if that cell is
off the board, a block or occupied, it loses {D.SLAM:.0%} of its max health instead.
Knockout: the pet leaves the board; the pet that dealt the blow heals {D.BOUNTY_HEAL:.0%} of its max health.

## The ring and the clock

The clock counts ended activations. From clock {first} the outer ring of cells (x or y equal to 0
or {SIZE - 1}) is deadly; from clock {second} the next ring (x or y equal to 1 or {SIZE - 2}) is deadly too. At clock
{D.CLOCK_CAP} the match stops.

## Scoring

A seat's points are the damage its pets dealt to enemy pets, each hit counted as damage divided
by the target's max health (damage beyond the target's remaining health does not count). On
top: +{D.SURVIVOR_POINTS} for the last seat standing and +{D.RUNNER_UP_POINTS} for the seat that fell last. If several
seats still stand when the match stops they share the bonuses of their places in proportion to the
share of health each has left; seats that fall on the same action share evenly. Most points
is first: scores are 1, 0.5 and 0, and tied seats share.

## Pets

| pet | types | hp | atk | def | spd | mv | trait |
|---|---|---|---|---|---|---|---|
{pet_rows}

## Skills

Each pet's five skills in order: its basic, then its four specials.

| skill | kind | element | pow | reach | cost | effect |
|---|---|---|---|---|---|---|
{skill_rows}

## View

```
{{"seat": 1, "phase": "battle", "clock": 7, "cap": {D.CLOCK_CAP}, "step": "move", "active": "luan",
 "arena": {{"id": "court", "field": [], "size": {SIZE},
           "tiles": {{"block": [[2, 2]], "cover": [], "high": [[3, 1]], "water": []}}}},
 "anchors": [[5, 1], [3, 5], [1, 1]], "ring": {{"level": 0, "next_at": {first}}}, "energy": [3, 2, 4],
 "pets": [{{"id": "luan", "seat": 1, "alive": true, "hp": 96, "max": 140, "pos": [3, 4],
           "types": ["gale", "ember"], "atk": 71, "def": 44, "mv": 3, "trait": {{"fly": true}},
           "basic": "ember_feather", "skills": ["spear_dive", "tempest"],
           "stages": {{"atk": 0, "def": 0, "spd": 0}}, "status": {{"chill": 1}}, "guard": 0,
           "gauge": 120, "speed": 54}}],
 "skills": {{"tempest": {{"kind": "hit", "el": "gale", "pow": 70, "reach": 4, "cost": 3, "push": 1}}}},
 "pool": [], "order": ["luan", "zheng"], "legal": [{{"type": "move", "pet": "luan", "to": [3, 4]}}]}}
```

`phase` is draft, loadout, place, battle or over. `anchors[s]` and `energy[s]` belong to seat s.
`pets` lists every drafted pet of every seat; `guard` is 0, 1 (braced) or 2 (guarding); `speed`
is the current speed; `status` maps a status to its count; `pos` is null before placement.
`skills` gives the numbers of every skill named in the view: `status` (put on the target),
`stage` and `self_stage` as [stat, steps], `splash` share, `push`, `vs` as [status, multiplier],
`haste` (gauge gained), `amount` (heal share), `area` (the status also reaches enemies next to
the target), `thorns`. `trait` keys: `boost` and `resist` as {{element: multiplier}}, `anchor`,
`fly`, `head_start`, `low_hp_spd`, `aura`, `regen`. `ring.level` is how many rings are deadly.
`pool` is the pets left to draft. `step` and `active` exist in battle. `legal` is there when the
decision is yours.

## Actions

```
{{"type": "draft", "pet": "luan"}}
{{"type": "loadout", "pet": "luan", "skills": ["spear_dive", "tempest"]}}
{{"type": "place", "pet": "luan", "at": [4, 5]}}
{{"type": "move", "pet": "luan", "to": [3, 3]}}
{{"type": "act", "pet": "luan", "skill": "tempest", "target": "komainu"}}
{{"type": "brace", "pet": "luan"}}
{{"type": "wait", "pet": "luan"}}
```

An answer that is late, broken or not in `legal` is replaced by the last entry of `legal`.
"""


GAME = Skirmish()
