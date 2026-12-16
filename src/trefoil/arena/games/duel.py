"""The card duel: two seats, two heroes each, a shared deck, hidden hands.

A small original engine. The hero cards are adapted from the owner's feiyue-world card game
(see ``duel_cards.py``); that game's own engine is not here and nothing claims this one plays
the same. What matters for the arena: skills interact, hands are hidden, resources are
tight, and a match is fast enough to play by the thousand."""

from __future__ import annotations

import random
from itertools import combinations
from typing import Any

from trefoil.arena.game import Action, Bot, Event, Game, Probe, View, random_bot
from trefoil.arena.games.duel_cards import (
    DECK,
    DRAW,
    FIRST_TURN_DRAW,
    GEAR_SLOT,
    HEROES,
    OFFER,
    ROUND_CAP,
    START_HAND,
    VALUE,
    hero_text,
)

_CARDS: list[tuple[str, int]] = []
for _offset, (_type, _name, _copies, _what) in enumerate(DECK):
    _CARDS += [(_type, (_offset * 3 + _copy * 5) % 13 + 1) for _copy in range(_copies)]
_TYPE = [card[0] for card in _CARDS]
_RANK = [card[1] for card in _CARDS]
_ORDER = (0, 2, 1, 3)  # hero index = seat * 2 + row; fronts act first, seat 0 opens
_PASS: Action = {"type": "pass"}
_END: Action = {"type": "end"}


class _Hero:
    __slots__ = ("id", "seat", "row", "hp", "max", "hand", "gear", "alive", "st", "uses", "once", "bank", "p")

    def __init__(self, hero_id: str, seat: int, row: int) -> None:
        spec = HEROES[hero_id]
        self.id = hero_id
        self.seat = seat
        self.row = row
        self.hp = self.max = spec["hp"]
        self.hand: list[int] = []
        self.gear: dict[str, int] = {}
        self.alive = True
        self.st: dict[str, int] = {}  # status -> index of the hero whose next turn ends it
        self.p = spec["p"]
        self.uses = {key[:-5]: value for key, value in self.p.items() if key.endswith("_uses")}
        self.once: dict[str, int] = {}  # skill -> round it was last used in
        self.bank = 0  # cards owed at the start of the next own turn

    def copy(self) -> _Hero:
        other = _Hero.__new__(_Hero)
        other.id, other.seat, other.row, other.hp, other.max = self.id, self.seat, self.row, self.hp, self.max
        other.hand, other.gear, other.alive, other.st = self.hand[:], dict(self.gear), self.alive, dict(self.st)
        other.uses, other.once, other.bank, other.p = dict(self.uses), dict(self.once), self.bank, self.p
        return other


class _State:
    __slots__ = ("rng", "offers", "picks", "heroes", "deck", "pile", "round", "pos", "active", "phase", "tu",
                 "outcome", "ev", "cache", "turns")

    def copy(self) -> _State:
        other = _State.__new__(_State)
        other.rng = random.Random()
        other.rng.setstate(self.rng.getstate())
        other.offers, other.picks = self.offers, list(self.picks)
        other.heroes = [hero.copy() for hero in self.heroes]
        other.deck, other.pile = self.deck[:], self.pile[:]
        other.round, other.pos, other.active, other.phase = self.round, self.pos, self.active, self.phase
        other.tu = {key: (set(value) if isinstance(value, set) else value) for key, value in self.tu.items()}
        other.outcome, other.ev, other.cache, other.turns = self.outcome, [], self.cache, self.turns
        return other


def _say(S: _State, kind: str, text: str, seat: int | None = None, private: int | None = None) -> None:
    event: Event = {"kind": kind, "text": text}
    if seat is not None:
        event["seat"] = seat
    if private is not None:
        event["private"] = private
    S.ev.append(event)


def _name(hero: _Hero) -> str:
    return f"{hero.id}(s{hero.seat})"


def _ally(S: _State, hero: _Hero) -> _Hero | None:
    other = S.heroes[hero.seat * 2 + 1 - hero.row]
    return other if other.alive else None


def _enemies(S: _State, hero: _Hero) -> list[int]:
    base = (1 - hero.seat) * 2
    return [index for index in (base, base + 1) if S.heroes[index].alive]


def _distance(S: _State, target: _Hero) -> int:
    covered = target.row == 1 and S.heroes[target.seat * 2].alive
    return 1 + covered + ("mount" in target.gear and _TYPE[target.gear["mount"]] == "veil") + target.p.get("evasion", 0)


def _reach(hero: _Hero) -> int:
    gear = {_TYPE[card] for card in hero.gear.values()}
    return 1 + ("bow" in gear) + ("wings" in gear) + hero.p.get("reach", 0)


def _limit(S: _State, hero: _Hero) -> int:
    """Strikes the active hero may play this turn."""
    return S.tu["limit"] + any(_TYPE[card] == "crossbow" for card in hero.gear.values())


def _in_reach(S: _State, hero: _Hero) -> list[int]:
    """Enemies the active hero may strike: those within reach or marked this turn; when
    nobody is, the nearest one (front first), so a turn is never without a target."""
    enemies = _enemies(S, hero)
    reach = _reach(hero)
    marked = S.tu.get("marked", ())
    found = [index for index in enemies if index in marked or _distance(S, S.heroes[index]) <= reach]
    if not found and enemies:
        found = [min(enemies, key=lambda index: (_distance(S, S.heroes[index]), index))]
    return found


def _draw(S: _State, hero: _Hero, count: int, base: bool = False) -> None:
    got = 0
    for _ in range(count):
        if not S.deck:
            if not S.pile:
                break
            S.deck, S.pile = S.pile, []
            S.rng.shuffle(S.deck)
        hero.hand.append(S.deck.pop())
        got += 1
    if got and not base and S.tu.get("release") and S.heroes[S.active] is hero and S.tu["echo"] < hero.p["echo_max"]:
        S.tu["echo"] += 1
        enemies = _enemies(S, hero)
        if enemies:
            target = S.heroes[min(enemies, key=lambda index: (S.heroes[index].hp, index))]
            _say(S, "echo", f"{_name(hero)} echoes: {_name(target)} loses {hero.p['echo']} HP", hero.seat)
            _lose(S, target, hero.p["echo"])


def _discard(S: _State, hero: _Hero, index: int) -> int:
    card = hero.hand.pop(index)
    S.pile.append(card)
    return card


def _toll(target: _Hero) -> int:
    """Extra cards an attack on this hero costs right now."""
    return target.p["toll"] if target.uses.get("toll", 0) > 0 else 0


def _cheapest(hero: _Hero) -> int:
    return min(range(len(hero.hand)), key=lambda index: (VALUE[_TYPE[hero.hand[index]]], _RANK[hero.hand[index]]))


def _heal(S: _State, hero: _Hero, amount: int, why: str) -> None:
    gained = min(amount, hero.max - hero.hp)
    if gained > 0:
        hero.hp += gained
        _say(S, "heal", f"{_name(hero)} heals {gained} ({why}), HP {hero.hp}", hero.seat)


def _lose(S: _State, hero: _Hero, amount: int) -> None:
    hero.hp -= amount
    _check(S, hero)


def _hit(S: _State, source: _Hero, hero: _Hero, amount: int, strike: bool = False) -> None:
    if strike and amount > 1 and "armor" in hero.gear:
        amount = 1
    if "shielded" in hero.st:
        amount -= HEROES["seraphina"]["p"]["aegis"]
    if amount <= 0:
        _say(S, "absorbed", f"{_name(hero)}'s shield absorbs the hit", hero.seat)
        return
    if "invert" in hero.st:
        del hero.st["invert"]
        _heal(S, hero, amount, "invert")
        return
    hero.hp -= amount
    _say(S, "damage", f"{_name(source)} deals {amount} to {_name(hero)}, HP {max(hero.hp, 0)}", source.seat)
    for other in (hero, _ally(S, hero)):
        if other is not None and other.id == "bai" and other.alive and other.once.get("solace") != S.round:
            other.once["solace"] = S.round
            _draw(S, other, other.p["solace"])
    _check(S, hero)


def _check(S: _State, hero: _Hero) -> None:
    while hero.hp <= 0 and hero.alive:
        holder = next(
            (other for other in (hero, _ally(S, hero)) if other is not None
             and any(_TYPE[card] == "dew" for card in other.hand)),
            None,
        )
        if holder is None:
            break
        _discard(S, holder, next(index for index, card in enumerate(holder.hand) if _TYPE[card] == "dew"))
        hero.hp = 1
        _say(S, "rescue", f"{_name(hero)} is kept alive by a dew from {_name(holder)}", hero.seat)
    if hero.hp > 0 or not hero.alive:
        return
    hero.alive = False
    hero.hp = 0
    S.pile += hero.hand + list(hero.gear.values())
    hero.hand, hero.gear, hero.st = [], {}, {}
    for other in S.heroes:
        for status in [status for status, source in other.st.items() if S.heroes[source] is hero]:
            del other.st[status]
    _say(S, "fallen", f"{_name(hero)} falls", hero.seat)
    if not S.heroes[hero.seat * 2].alive and not S.heroes[hero.seat * 2 + 1].alive and S.outcome is None:
        S.outcome = _outcome(S, 1 - hero.seat, "both enemy heroes fell")


def _standing(S: _State, seat: int) -> tuple[int, int, int]:
    mine = [hero for hero in S.heroes[seat * 2:seat * 2 + 2] if hero.alive]
    return sum(hero.hp for hero in mine), len(mine), sum(len(hero.hand) for hero in mine)


def _outcome(S: _State, winner: int | None, reason: str) -> dict[str, Any]:
    scores = [0.5, 0.5] if winner is None else [1.0 if seat == winner else 0.0 for seat in (0, 1)]
    return {
        "scores": scores,
        "ranking": [0, 1] if winner in (None, 0) else [1, 0],
        "reason": reason,
        "detail": {
            "rounds": S.round, "turns": S.turns, "draw": winner is None,
            "hp": [_standing(S, 0)[0], _standing(S, 1)[0]] if S.heroes else [0, 0],
            "heroes": [[hero.id for hero in S.heroes[seat * 2:seat * 2 + 2]] for seat in (0, 1)],
        },
    }


def _on_standing(S: _State, reason: str) -> dict[str, Any]:
    if not S.heroes:
        return _outcome(S, None, reason)
    left, right = _standing(S, 0), _standing(S, 1)
    return _outcome(S, None if left == right else (0 if left > right else 1), reason)


def _hand_limit(hero: _Hero) -> int:
    return hero.hp + hero.p.get("hand_limit", 0)


def _begin(S: _State) -> None:
    """Everything that happens by rule at the start of the active hero's turn."""
    hero = S.heroes[S.active]
    S.tu = {"strikes": 0, "limit": 1, "brew": False, "brewed": False, "used": set(), "echo": 0, "bonus": 0}
    for other in S.heroes:
        for status in [status for status, source in other.st.items() if source == S.active]:
            del other.st[status]
    if hero.id == "rosa":
        hero.once.pop("echo_step", None)
    if hero.id == "madeleine" and len(hero.hand) < hero.p["pantry_below"]:
        _draw(S, hero, hero.p["pantry"])
    if hero.bank:
        owed, hero.bank = hero.bank, 0
        _draw(S, hero, owed)
    if hero.uses.pop("charged", 0):
        S.tu["release"] = True
        _say(S, "release", f"{_name(hero)} opens a release turn", hero.seat)
        _draw(S, hero, hero.p["release_draw"])
    if not hero.alive or S.outcome is not None:
        return
    if hero.id == "cecilia" and hero.hp <= hero.p["second_wind_at"]:
        _heal(S, hero, hero.p["second_wind"], "second wind")
    ally = _ally(S, hero)
    if (ally is not None and ally.id == "bai" and hero.hp < hero.max and hero.hp <= ally.p["tend_at"]
            and ally.once.get("tend") != S.round):
        ally.once["tend"] = S.round
        _heal(S, hero, ally.p["tend"], "tend")
    if hero.id == "yuntang" and hero.hp <= hero.p["resolve_at"]:
        S.tu["bonus"] = hero.p["resolve"]
    S.phase = "prep"


def _after_prep(S: _State) -> None:
    hero = S.heroes[S.active]
    if not S.tu.get("skip_draw"):
        _draw(S, hero, FIRST_TURN_DRAW if S.turns == 0 else DRAW, base=True)
    if S.tu.get("rest"):
        hero.bank += hero.p["rest_draw"]
        _finish(S)
    else:
        S.phase = "play"


def _finish(S: _State) -> None:
    """Close the active hero's turn and open the next living hero's."""
    S.turns += 1
    S.tu = {}
    while S.outcome is None:
        S.pos += 1
        if S.pos == len(_ORDER):
            S.pos = 0
            S.round += 1
            if S.round > ROUND_CAP:
                S.round = ROUND_CAP
                S.outcome = _on_standing(S, f"round cap ({ROUND_CAP}) reached, decided on standing")
                return
        if S.heroes[_ORDER[S.pos]].alive:
            S.active = _ORDER[S.pos]
            _begin(S)
            return


def _costs(count: int, size: int) -> list[list[int]]:
    """Every way to pay ``size`` cards out of a hand of ``count``, as lists of hand indices."""
    return [list(cost) for cost in combinations(range(count), size)]


def _pairs(count: int) -> list[list[int]]:
    return _costs(count, 2)


def _skill(hero_index: int, skill: str, **more: Any) -> Action:
    return {"type": "skill", "skill": skill, "hero": hero_index, **more}


def _options(S: _State) -> list[Action]:
    hero = S.heroes[S.active]
    me = S.active
    tu = S.tu
    used = tu["used"]
    size = len(hero.hand)
    out: list[Action] = []
    if S.phase == "prep":
        ally = _ally(S, hero)
        if ally is not None and ally.hand and ally.once.get("lend") != S.round:
            if ally.id == "feiyue":
                out += [_skill(ally.seat * 2 + ally.row, "gift", card=index) for index in range(len(ally.hand))]
            elif ally.id == "seraphina" and "shielded" not in hero.st:
                out += [_skill(ally.seat * 2 + ally.row, "aegis", card=index) for index in range(len(ally.hand))]
        if hero.id == "seraphina" and hero.hp < hero.max and "mend" not in used:
            out += [_skill(me, "mend", card=index) for index in range(size)]
        for hero_id, skill, limit in (("yunheng", "deduce", "deduce_max"), ("shenlan", "swap", "swap_max")):
            if hero.id == hero_id and skill not in used:
                out += [_skill(me, skill, cards=[index]) for index in range(size)]
                if hero.p[limit] >= 2:
                    out += [_skill(me, skill, cards=pair) for pair in _pairs(size)]
        if hero.id == "rosa" and "cycle" not in used:
            out += [_skill(me, "cycle", card=index) for index in range(size)]
        if hero.id == "yechuan" and "stance" not in used:
            out += [_skill(me, "rush"), _skill(me, "rest")]
        if hero.id == "haibara" and "invert" not in used and hero.uses["invert"] > 0 and "invert" not in hero.st:
            out.append(_skill(me, "invert"))
        out.append(_PASS)
    elif S.phase == "play":
        enemies = _enemies(S, hero)
        reach = _in_reach(S, hero)
        burden = S.heroes[hero.st["burdened"]].p["burden"] if "burdened" in hero.st else 0
        tolls = {index: _toll(S.heroes[index]) for index in enemies}
        ally = _ally(S, hero)
        for index, card in enumerate(hero.hand):
            kind = _TYPE[card]
            if kind == "strike":
                if tu["strikes"] < _limit(S, hero):
                    out += [{"type": "play", "card": index, "target": target} for target in reach
                            if size - 1 >= tolls[target] + burden]
            elif kind == "dew":
                out += [{"type": "play", "card": index, "target": other.seat * 2 + other.row}
                        for other in (hero, ally) if other is not None and other.hp < other.max]
            elif kind == "brew":
                if not tu["brewed"]:
                    out.append({"type": "play", "card": index})
            elif kind == "duel":
                out += [{"type": "play", "card": index, "target": target} for target in enemies
                        if S.heroes[target].id != "oren" or size - 1 >= tolls[target]]  # only 奥伦 tolls duels
            elif kind != "dodge":
                out.append({"type": "play", "card": index})
        if hero.id == "emilie" and "pilfer" not in used and hero.uses["pilfer"] > 0:
            out += [_skill(me, "pilfer", target=target) for target in enemies if S.heroes[target].hand]
        if hero.id in ("cecilia", "eli"):
            skill = "close" if hero.id == "cecilia" else "mark"
            if skill not in used:
                out += [_skill(me, skill, target=target) for target in enemies if target not in reach]
        if hero.id == "fuli" and "blaze" not in used and hero.hp >= 2:
            out.append(_skill(me, "blaze"))
        if hero.id == "yunheng" and "burden" not in used:
            out += [_skill(me, "burden", target=target) for target in enemies
                    if "burdened" not in S.heroes[target].st]
        if hero.id == "caspar" and "trade" not in used:
            others = [index for index in range(4) if index != me and S.heroes[index].alive and S.heroes[index].hand]
            out += [_skill(me, "trade", card=index, target=target) for index in range(size) for target in others]
        if hero.id == "yuefei" and "expose" not in used:
            out += [_skill(me, "expose", cards=cost, target=target) for cost in _costs(size, hero.p["expose_cost"])
                    for target in enemies if "exposed" not in S.heroes[target].st]
        if hero.id == "shenlan" and "contest" not in used:
            out += [_skill(me, "contest", card=index, target=target) for index in range(size)
                    for target in enemies if S.heroes[target].hand]
        out.append(_END)
    elif S.phase == "end":
        if "ended" not in used:
            if hero.id == "madeleine" or (hero.id == "mirei" and hero.uses["bank"] > 0):
                out += [_skill(me, "bank", card=index) for index in range(size)]
            if hero.id == "kanon":
                out += [_skill(me, "charge", cards=cost) for cost in _costs(size, hero.p["charge_cost"])]
        out.append(_PASS)
    elif S.phase == "discard" and size > _hand_limit(hero):
        out = [{"type": "discard", "card": index} for index in range(size)]
    return out


def _settle(S: _State) -> None:
    """Run everything that needs no decision, then cache the options of the next one."""
    while S.outcome is None:
        if S.phase == "pick":
            seat = 0 if S.picks[0] is None else 1
            offer = S.offers[seat]
            S.cache = [{"type": "pick", "front": front, "back": back}
                       for front in offer for back in offer if front != back]
            return
        if not S.heroes[S.active].alive:
            _finish(S)
            continue
        options = _options(S)
        if len(options) > 1:
            S.cache = options
            return
        if S.phase == "prep":
            _after_prep(S)
        elif S.phase == "play":
            S.phase = "end"
        elif S.phase == "end":
            S.phase = "discard"
        else:
            _finish(S)
    S.cache = []


def _setup(S: _State) -> None:
    S.heroes = [_Hero(S.picks[seat][row], seat, row) for seat in (0, 1) for row in (0, 1)]
    for index in _ORDER:
        _draw(S, S.heroes[index], START_HAND, base=True)
    rows = ", ".join(f"{_name(hero)} {'front' if hero.row == 0 else 'back'}" for hero in S.heroes)
    _say(S, "setup", "heroes: " + rows)
    S.round, S.pos, S.active = 1, 0, _ORDER[0]
    _begin(S)


def _strike(S: _State, hero: _Hero, index: int, target: _Hero) -> None:
    tu = S.tu
    _discard(S, hero, index)
    extra = (S.heroes[hero.st["burdened"]].p["burden"] if "burdened" in hero.st else 0)
    if _toll(target):
        target.uses["toll"] -= 1
        extra += target.p["toll"]
    for _ in range(extra):
        _discard(S, hero, _cheapest(hero))
    tu["strikes"] += 1
    boost, tu["brew"] = tu["brew"], False
    dodge = next((slot for slot, card in enumerate(target.hand) if _TYPE[card] == "dodge"), None)
    if dodge is not None:
        _discard(S, target, dodge)
        _say(S, "dodged", f"{_name(hero)} strikes {_name(target)}: dodged", hero.seat)
        if hero.id == "fuli" or (hero.id == "eli" and hero.uses["spark"] > 0):
            if hero.id == "eli":
                hero.uses["spark"] -= 1
            _draw(S, hero, hero.p["spark"])
        for other in S.heroes:
            if not other.alive:
                continue
            if other.id == "yuefei" and other.once.get("riposte") != S.round:
                other.once["riposte"] = S.round
                _draw(S, other, other.p["riposte"])
            elif other.id == "rosa" and other.uses["echo"] > 0 and "echo_step" not in other.once:
                other.once["echo_step"] = S.round
                other.uses["echo"] -= 1
                _draw(S, other, other.p["echo_step"])
    else:
        amount = 1 + boost + tu["bonus"]
        if "exposed" in target.st:
            amount += S.heroes[target.st["exposed"]].p["expose"]
        if hero.id == "haibara":
            amount += min(hero.p["heavy"] * len(hero.gear), hero.p["heavy_max"])
        _hit(S, hero, target, amount, strike=True)
    if tu.get("rush") and hero.alive:
        tu["rush"] = False
        _draw(S, hero, hero.p["rush_draw"])


def _duel(S: _State, hero: _Hero, index: int, target: _Hero) -> None:
    _discard(S, hero, index)
    if target.id == "oren" and target.uses["toll"]:
        target.uses["toll"] -= 1
        for _ in range(target.p["toll"]):
            _discard(S, hero, _cheapest(hero))
    _say(S, "duel", f"{_name(hero)} duels {_name(target)}", hero.seat)
    turn, other = target, hero
    while True:
        strikes = [slot for slot, card in enumerate(turn.hand) if _TYPE[card] == "strike"]
        if not strikes:
            _hit(S, other, turn, 1)
            return
        _discard(S, turn, min(strikes, key=lambda slot: _RANK[turn.hand[slot]]))
        turn, other = other, turn


def _use_skill(S: _State, action: Action) -> None:
    owner = S.heroes[action["hero"]]
    hero = S.heroes[S.active]
    skill = action["skill"]
    target = S.heroes[action["target"]] if "target" in action else None
    p = owner.p
    S.tu["used"].add(skill)
    if "card" in action and skill not in ("trade", "contest"):
        _discard(S, owner, action["card"])
    for index in sorted(action.get("cards", ()), reverse=True):
        _discard(S, owner, index)
    aim = f" on {_name(target)}" if target is not None else ""
    _say(S, "skill", f"{_name(owner)} uses {skill}{aim}", owner.seat)
    if skill == "gift":
        owner.once["lend"] = S.round
        _draw(S, hero, p["gift_draw"])
    elif skill == "aegis":
        owner.once["lend"] = S.round
        hero.st["shielded"] = S.active  # ends at this ally's own next turn; the shield's size is 塞拉菲娜's
    elif skill == "mend":
        _heal(S, owner, p["mend"], "mend")
    elif skill in ("deduce", "swap"):
        count = len(action["cards"])
        _draw(S, owner, count + (p.get("deduce_bonus", 0) if count == p.get("deduce_max") else 0))
    elif skill == "cycle":
        _draw(S, owner, 1)
    elif skill == "rush":
        S.tu["used"].add("stance")
        S.tu["skip_draw"] = S.tu["rush"] = True
        S.tu["limit"] += p["rush_strikes"]
    elif skill == "rest":
        S.tu["used"].add("stance")
        S.tu["rest"] = True
    elif skill == "invert":
        owner.uses["invert"] -= 1
        owner.st["invert"] = action["hero"]
        S.tu["skip_draw"] = True
    elif skill == "pilfer":
        owner.uses["pilfer"] -= 1
        owner.hand.append(target.hand.pop(S.rng.randrange(len(target.hand))))
        _draw(S, target, p["pilfer_refund"], base=True)
    elif skill in ("close", "mark"):
        S.tu["marked"] = set(S.tu.get("marked", ())) | {action["target"]}
    elif skill == "blaze":
        S.tu["limit"] += p["blaze_strikes"]
        _lose(S, owner, p["blaze_cost"])
        if owner.alive:
            _draw(S, owner, p["blaze_draw"])
    elif skill == "burden":
        target.st["burdened"] = action["hero"]
    elif skill == "trade":
        taken = target.hand.pop(S.rng.randrange(len(target.hand)))
        target.hand.append(owner.hand.pop(action["card"]))
        owner.hand.append(taken)
    elif skill == "expose":
        target.st["exposed"] = action["hero"]
    elif skill == "contest":
        mine = owner.hand.pop(action["card"])
        slot = max(range(len(target.hand)), key=lambda index: (_RANK[target.hand[index]], -index))
        theirs = target.hand.pop(slot)
        S.pile += [mine, theirs]
        _say(S, "contest", f"{_name(owner)} shows {_TYPE[mine]} rank {_RANK[mine]}, {_name(target)} shows "
                           f"{_TYPE[theirs]} rank {_RANK[theirs]}", owner.seat)
        if _RANK[mine] != _RANK[theirs]:
            _lose(S, target if _RANK[mine] > _RANK[theirs] else owner, p["contest"])
            if _RANK[mine] > _RANK[theirs] and owner.alive:
                _draw(S, owner, p["contest_draw"])
    elif skill == "bank":
        S.tu["used"].add("ended")
        owner.bank += p["bank_draw"]
        if "bank" in owner.uses:
            owner.uses["bank"] -= 1
    elif skill == "charge":
        S.tu["used"].add("ended")
        owner.uses["charged"] = 1


def _hero_view(S: _State, index: int, seat: int) -> dict[str, Any]:
    hero = S.heroes[index]
    shown: dict[str, Any] = {
        "i": index, "seat": hero.seat, "row": "front" if hero.row == 0 else "back", "id": hero.id,
        "hp": hero.hp, "max": hero.max, "alive": hero.alive, "cards": len(hero.hand),
        "gear": {slot: _TYPE[card] for slot, card in hero.gear.items()},
        "status": sorted(hero.st), "uses": {key: value for key, value in hero.uses.items() if key != "charged"},
        "bank": hero.bank, "charged": bool(hero.uses.get("charged")),
        "distance": _distance(S, hero), "reach": _reach(hero), "hand_limit": _hand_limit(hero),
    }
    if hero.seat == seat:
        shown["hand"] = [[_TYPE[card], _RANK[card]] for card in hero.hand]
    return shown


class Duel(Game):
    name = "duel"
    title = "Card duel (星律对决, adapted)"
    seats = 2
    token_cap = 1900  # the greedy baseline below measures 770 with trefoil.arena.limits.count_tokens
    max_decisions = 1500

    def new(self, seed: int) -> _State:
        S = _State()
        S.rng = random.Random(seed)
        dealt = S.rng.sample(sorted(HEROES), OFFER * 2)
        S.offers = (dealt[:OFFER], dealt[OFFER:])
        S.picks = [None, None]
        S.heroes = []
        S.deck = list(range(len(_CARDS)))
        S.rng.shuffle(S.deck)
        S.pile = []
        S.round, S.pos, S.active, S.phase = 0, 0, 0, "pick"
        S.tu, S.outcome, S.ev, S.cache, S.turns = {}, None, [], [], 0
        _settle(S)
        return S

    def to_move(self, state: _State) -> int | None:
        if state.outcome is not None:
            return None
        if state.phase == "pick":
            return 0 if state.picks[0] is None else 1
        return state.heroes[state.active].seat

    def legal(self, state: _State) -> list[Action]:
        return state.cache

    def apply(self, state: _State, action: Action, note: str = "") -> list[Event]:
        S = state
        if action not in S.cache:
            raise ValueError(f"not a legal action: {action!r}")
        kind = action["type"]
        if kind == "pick":
            seat = 0 if S.picks[0] is None else 1
            S.picks[seat] = (action["front"], action["back"])
            _say(S, "pick", f"seat {seat} has chosen its heroes", seat)
            if seat == 1:
                _setup(S)
        elif kind == "skill":
            _use_skill(S, action)
        elif kind == "play":
            hero = S.heroes[S.active]
            card = _TYPE[hero.hand[action["card"]]]
            if card == "strike":
                _strike(S, hero, action["card"], S.heroes[action["target"]])
            elif card == "duel":
                _duel(S, hero, action["card"], S.heroes[action["target"]])
            elif card == "dew":
                _discard(S, hero, action["card"])
                _heal(S, S.heroes[action["target"]], 1, "dew")
            elif card == "brew":
                _discard(S, hero, action["card"])
                S.tu["brew"] = S.tu["brewed"] = True
                _say(S, "brew", f"{_name(hero)} drinks a brew", hero.seat)
            else:
                slot = GEAR_SLOT[card]
                if slot in hero.gear:
                    S.pile.append(hero.gear[slot])
                hero.gear[slot] = hero.hand.pop(action["card"])
                _say(S, "gear", f"{_name(hero)} equips {card}", hero.seat)
                if hero.id == "caspar" or (hero.id == "bruno" and "tinker" not in S.tu["used"]):
                    S.tu["used"].add("tinker")
                    _draw(S, hero, hero.p["tinker"])
        elif kind == "discard":
            _discard(S, S.heroes[S.active], action["card"])
        elif kind == "end":
            S.phase = "end"
        elif S.phase == "prep":
            _after_prep(S)
        else:  # pass in the end phase
            S.phase = "discard"
        _settle(S)
        events, S.ev = S.ev, []
        return events

    def view(self, state: _State, seat: int) -> View:
        S = state
        mover = self.to_move(S)
        shown: View = {"seat": seat, "phase": "over" if S.outcome is not None else S.phase, "round": S.round,
                       "round_cap": ROUND_CAP, "to_move": mover, "deck": len(S.deck)}
        if not S.heroes:
            shown["offer"] = [{"id": hero_id, "hp": HEROES[hero_id]["hp"]} for hero_id in S.offers[seat]]
            shown["heroes"] = []
        else:
            pile: dict[str, int] = {}
            for card in S.pile:
                pile[_TYPE[card]] = pile.get(_TYPE[card], 0) + 1
            shown["pile"] = pile
            shown["active"] = S.active
            shown["heroes"] = [_hero_view(S, index, seat) for index in range(4)]
            if S.tu:
                tu = S.tu
                shown["turn"] = {
                    "strikes": tu["strikes"], "limit": _limit(S, S.heroes[S.active]), "brew": tu["brew"],
                    "used": sorted(tu["used"]), "bonus": tu["bonus"], "release": bool(tu.get("release")),
                    "rush": bool(tu.get("rush")),
                    "in_reach": _in_reach(S, S.heroes[S.active]),
                }
        if mover == seat:
            shown["legal"] = S.cache
        return shown

    def result(self, state: _State) -> dict[str, Any] | None:
        return state.outcome

    def adjudicate(self, state: _State) -> dict[str, Any]:
        return state.outcome or _on_standing(state, "stopped at the decision cap, decided on standing")

    def clone(self, state: _State) -> _State:
        return state.copy()

    def evaluate(self, state: _State, seat: int) -> float:
        if state.outcome is not None:
            return state.outcome["scores"][seat]
        if not state.heroes:
            return 0.5
        mine, theirs = _standing(state, seat), _standing(state, 1 - seat)
        left, right = mine[0] + 0.15 * mine[2], theirs[0] + 0.15 * theirs[2]
        return min(0.99, max(0.01, 0.5 + 0.5 * (left - right) / (left + right + 1)))

    def baselines(self) -> dict[str, Bot]:
        return {"random": random_bot, "greedy": greedy_bot}

    def probes(self) -> list[Probe]:
        return list(PROBES)

    def rules(self) -> str:
        return _rules()


# --- the greedy baseline: reads a view like any submitted bot, no engine access ----------------------------

_KEEP = {"dew": 6, "dodge": 5, "strike": 4, "duel": 3, "brew": 2}


def greedy_bot(view: View) -> Action:
    """Plays the action with the highest fixed score: gear, brew, strike the weakest, heal, spend what is cheap."""
    legal = view["legal"]
    if view["phase"] == "pick":
        hp = {offer["id"]: offer["hp"] for offer in view["offer"]}
        return max(legal, key=lambda action: (hp[action["front"]] + hp[action["back"]], hp[action["front"]]))
    heroes = view["heroes"]
    me = heroes[view["active"]]
    hand = me["hand"]
    turn = view["turn"]
    strikes = sum(card[0] == "strike" for card in hand)
    can_strike = any(a["type"] == "play" and hand[a["card"]][0] == "strike" for a in legal)

    def keep(owner: dict[str, Any], index: int) -> int:
        return _KEEP.get(owner["hand"][index][0], 1)

    def score(action: Action) -> float:
        kind = action["type"]
        if kind == "discard":
            return -keep(me, action["card"]) - hand[action["card"]][1] / 100
        if kind == "play":
            card = hand[action["card"]][0]
            if card == "strike":
                target = heroes[action["target"]]
                return 50 + 10 * ("exposed" in target["status"]) - target["hp"]
            if card == "dew":
                return 65 + heroes[action["target"]]["max"] - heroes[action["target"]]["hp"]
            if card == "brew":
                return 60 if can_strike else -1
            if card == "duel":
                return 45 - heroes[action["target"]]["hp"] if strikes else -1
            slot = {"crossbow": "weapon", "bow": "weapon", "ward": "armor"}.get(card, "mount")
            return 70 if slot not in me["gear"] else -1
        if kind != "skill":
            return 0
        skill = action["skill"]
        owner = heroes[action["hero"]]
        costs = [keep(owner, index) for index in action.get("cards", [action["card"]] if "card" in action else [])]
        worst = max(costs, default=0)
        if skill in ("gift", "mend", "bank"):
            return 30 - worst if worst <= 4 else -1
        if skill == "aegis":
            return 20 - worst if worst <= 3 else -1
        if skill in ("deduce", "swap", "cycle", "trade"):
            return 12 - worst if worst <= 2 else -1
        if skill == "burden":
            return 54 + heroes[action["target"]]["cards"] / 10
        if skill == "charge":
            return 25 - worst if worst <= 4 else -1
        if skill == "expose":
            spent = sum(owner["hand"][index][0] == "strike" for index in action["cards"])
            return 56 if worst <= 4 and strikes - spent >= 1 and turn["strikes"] < turn["limit"] else -1
        if skill == "contest":
            return 52 if hand[action["card"]][1] >= 9 else -1
        if skill in ("close", "mark"):
            return 58 - heroes[action["target"]]["hp"] if strikes and turn["strikes"] < turn["limit"] else -1
        if skill == "blaze":
            return 57 if me["hp"] >= 3 else -1
        if skill == "rush":
            return 25 if strikes >= 2 else -1
        if skill == "rest":
            return 15 if strikes == 0 and me["hp"] == me["max"] else -1
        if skill == "invert":
            return 30 if me["hp"] <= 2 else -1
        return 55  # pilfer
    return max(legal, key=score)


# --- probes: habits an author may claim, checked from (view, action) alone ---------------------------------

def _card(view: View, action: Action) -> str:
    if action.get("type") != "play" or view.get("phase") != "play":
        return ""
    return view["heroes"][view["active"]]["hand"][action["card"]][0]


def _legal_cards(view: View) -> set[str]:
    hand = view["heroes"][view["active"]]["hand"]
    return {hand[a["card"]][0] for a in view["legal"] if a["type"] == "play"}


def _probe_heal(view: View, action: Action) -> bool | None:
    if view.get("phase") != "play" or "dew" not in _legal_cards(view):
        return None
    low = {a["target"] for a in view["legal"] if a["type"] == "play" and "target" in a
           and view["heroes"][a["target"]]["seat"] == view["seat"] and view["heroes"][a["target"]]["hp"] <= 2}
    if not low:
        return None
    if _card(view, action) == "dew":
        return action["target"] in low
    return False if action.get("type") == "end" else None


def _probe_weakest(view: View, action: Action) -> bool | None:
    if _card(view, action) not in ("strike", "duel"):
        return None
    card = _card(view, action)
    hand = view["heroes"][view["active"]]["hand"]
    targets = {a["target"] for a in view["legal"] if a["type"] == "play" and hand[a["card"]][0] == card}
    hps = {target: view["heroes"][target]["hp"] for target in targets}
    if len(set(hps.values())) < 2:
        return None
    return hps[action["target"]] == min(hps.values())


def _probe_no_idle_strike(view: View, action: Action) -> bool | None:
    if view.get("phase") != "play" or action.get("type") != "end":
        return None
    return "strike" not in _legal_cards(view)


def _probe_skills(view: View, action: Action) -> bool | None:
    if view.get("phase") != "play" or not any(a["type"] == "skill" for a in view["legal"]):
        return None
    if action.get("type") == "skill":
        return True
    return False if action.get("type") == "end" else None


def _probe_keep_dodge(view: View, action: Action) -> bool | None:
    if action.get("type") != "discard":
        return None
    kinds = [card[0] for card in view["heroes"][view["active"]]["hand"]]
    if "dodge" not in kinds or all(kind in ("dodge", "dew") for kind in kinds):
        return None
    return kinds[action["card"]] != "dodge"


def _probe_brew_first(view: View, action: Action) -> bool | None:
    cards = _legal_cards(view) if view.get("phase") == "play" else set()
    if not {"brew", "strike"} <= cards:
        return None
    card = _card(view, action)
    return True if card == "brew" else (False if card == "strike" else None)


def _probe_gear(view: View, action: Action) -> bool | None:
    if view.get("phase") != "play":
        return None
    me = view["heroes"][view["active"]]
    open_slots = {GEAR_SLOT[kind] for kind in _legal_cards(view) if kind in GEAR_SLOT} - set(me["gear"])
    if not open_slots:
        return None
    if _card(view, action) in GEAR_SLOT:
        return True
    return False if action.get("type") == "end" else None


PROBES = (
    Probe("heals_when_low", "heals a hero of its own at 2 HP or less before ending a turn in which a dew is playable",
          _probe_heal),
    Probe("hits_weakest", "aims strikes and duels at the legal target with the lowest HP", _probe_weakest),
    Probe("no_idle_strike", "never ends a turn while a strike is still playable", _probe_no_idle_strike),
    Probe("uses_skills", "uses an open hero skill in the play phase instead of ending the turn with it unused",
          _probe_skills),
    Probe("keeps_dodge", "when discarding down, throws away something other than a dodge", _probe_keep_dodge),
    Probe("brew_first", "drinks a brew before striking when it holds both", _probe_brew_first),
    Probe("equips_gear", "equips gear into an empty slot instead of ending the turn with it in hand", _probe_gear),
)


def _rules() -> str:
    deck = "\n".join(f"- `{kind}` {name} x{copies}: {what}" for kind, name, copies, what in DECK)
    heroes = "\n".join(f"- `{hero_id}` {hero['name']} (HP {hero['hp']}): {hero_text(hero_id)}"
                       for hero_id, hero in HEROES.items())
    order = ", ".join(f"`{kind}`" for kind in sorted(VALUE, key=VALUE.get))
    return f"""# Card duel

Two seats. Each seat fields two heroes, one in the **front** row and one in the **back** row, and wins when both
enemy heroes have fallen. Hands and the deck order are hidden; everything else is public.

## Setup
The seed deals each seat {OFFER} of the 20 heroes. Each seat picks two of its three, one front and one back, without
seeing the other seat's offer or pick (one decision). Every hero then draws {START_HAND} cards. Each hero has its own
hand, HP and gear. Hero indices are fixed for the match: 0 = seat 0 front, 1 = seat 0 back, 2 = seat 1 front,
3 = seat 1 back.

## Rounds and turns
Heroes act in the order 0, 2, 1, 3; fallen heroes are skipped. After round {ROUND_CAP} the match is decided on
standing: more total HP on living heroes, then more living heroes, then more cards in hand, else a draw (0.5 each).
A hero's turn has these steps:
1. **Start** (automatic): statuses this hero placed expire; start-of-turn skills fire.
2. **Prep** (decision, only if a prep skill is open): use prep skills, then `{{"type": "pass"}}`.
3. **Draw** (automatic): draw {DRAW} cards ({FIRST_TURN_DRAW} on the very first turn of the match).
4. **Play** (decisions): play cards and play-phase skills in any order, then `{{"type": "end"}}`.
5. **End** (decision, only if an end skill is open): at most one end skill, or `{{"type": "pass"}}`.
6. **Discard** (decisions): while the hand is larger than the hand limit (current HP plus bonuses), discard one card.
Steps with nothing to decide are skipped. The deck is reshuffled from the discard pile when it runs out.

## Distance and reach
A front hero is at distance 1. A back hero is at distance 2 while its front ally lives, else 1. Add 1 for a `veil`
and for skills that say so. A hero's reach is 1, plus 1 each for `bow`, `wings` and skills that say so. The strike
limit is 1 per turn, plus what a `crossbow` and skills add. A strike
may target an enemy whose distance is at most the attacker's reach. If no enemy is within reach, the nearest one
(front first on a tie) counts as in reach. The view lists the legal targets in `turn.in_reach`.

## Cards
{deck}

Gear stays on the hero; a new piece in an occupied slot replaces the old one.

**Strike**: if the target holds a `dodge`, one is discarded automatically and the strike does nothing. Otherwise it
deals 1 damage plus bonuses (brew, skills). **Damage** is reduced by shields; a hero at 0 HP is saved by a `dew` from
its own hand, else from its ally's hand (automatic, back to 1 HP), else it falls and its cards are discarded.
**HP loss** (from skills that say "loses HP") ignores shields and armor but can also be survived with a dew.
**Duel**: starting with the target, the two heroes take turns discarding one `strike` (lowest rank first, automatic);
the first who cannot takes 1 damage.
**Extra costs** (tolls, burden): the attacker's cheapest other cards are discarded automatically, in this order of
type (then lowest rank): {order}. An attack whose extra cost cannot be paid is not legal.
Every card has a rank 1 to 13, which only matters for `contest`.

## Heroes
"Once per round" refers to the round counter; "prep" skills of an ally are used in the *other* hero's prep step.
{heroes}

## What a bot receives
`choose(view)` is called for every decision of your seat and must return one element of `view["legal"]`.
```
view = {{
  "seat": 0, "phase": "pick" | "prep" | "play" | "end" | "discard", "round": 3, "round_cap": {ROUND_CAP},
  "to_move": 0, "deck": 31,
  "offer": [{{"id": "bai", "hp": 3}}, ...],        # pick phase only (then "heroes" is [])
  "active": 1,                                    # index of the hero whose turn it is
  "pile": {{"strike": 9, "dodge": 4}},              # discard pile, counted by card type
  "heroes": [{{"i": 0, "seat": 0, "row": "front", "id": "bai", "hp": 2, "max": 3, "alive": true, "cards": 4,
              "hand": [["strike", 7], ["dew", 12]],    # [type, rank]; only on your own heroes
              "gear": {{"weapon": "bow"}}, "status": ["shielded"], "uses": {{"toll": 3}}, "bank": 0, "charged": false,
              "distance": 1, "reach": 2, "hand_limit": 2}}, ...],   # always 4 entries, by hero index
  "turn": {{"strikes": 0, "limit": 1, "brew": false, "used": ["pilfer"], "bonus": 0, "release": false,
           "rush": false, "in_reach": [2]}},
  "legal": [...]
}}
```
Statuses: `exposed` (takes more strike damage), `burdened` (its strikes cost extra), `shielded` (takes less damage),
`invert` (next damage heals). `uses` counts what is left of per-match limits. `bank` is the number of cards owed at
the hero's next turn start; `charged` marks a coming release turn.

Actions, exactly as they appear in `legal`:
- `{{"type": "pick", "front": "bai", "back": "oren"}}`
- `{{"type": "play", "card": 2, "target": 3}}`: play hand card 2 of the active hero (`target` for strike, duel, dew)
- `{{"type": "skill", "skill": "gift", "hero": 0, "card": 1}}`: `hero` is the hero that owns the skill; `card` /
  `cards` index *that* hero's hand (cards paid as the cost); `target` is a hero index
- `{{"type": "discard", "card": 0}}`, `{{"type": "end"}}`, `{{"type": "pass"}}`
The last legal action is always the safe default (pass, end the turn, discard the last card, or the last pick).
"""


GAME = Duel()
