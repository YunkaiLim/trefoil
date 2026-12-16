"""The tower: a solo run through ten floors of house rules, for bots that are rule systems.

After the side quest "邪修 · 规则怪谈" (十层空楼) of the owner's game Feiyue World. Every
rule and every gatekeeper statement reaches the bot as data in one small rule language; the
grammar is known from the start, the rules are not. Some appear mid-floor, some are sealed
until read, some contradict each other, and some of the guide's bind nobody. A bot may break
a rule on purpose ("defy") and pay its cost in points; each break is judged afterwards.

Nothing is random once a run is built from its seed, so a state clones in microseconds."""

from __future__ import annotations

import random
from itertools import permutations
from typing import Any

from trefoil.arena.game import Action, Bot, Event, Game, Probe, View, random_bot
from trefoil.arena.games import tower_data as D

KEEPERS = ("a", "b", "c")
DOORS = ("L", "M", "R")
_ENDED_BADLY = ("fell", "claimed", "stuck")


# --- the rule language: one reading, used by the engine and by the bots below -----------------

def _get(space: dict[str, Any], path: str) -> Any:
    value: Any = space
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def holds(cond: list[Any], space: dict[str, Any]) -> bool:
    """One condition: ``[path, op, value]``, ``["not", cond]``, ``["any", cond, ...]`` or ``["all", cond, ...]``."""
    head = cond[0]
    if head == "not":
        return not holds(cond[1], space)
    if head == "any":
        return any(holds(item, space) for item in cond[1:])
    if head == "all":
        return all(holds(item, space) for item in cond[1:])
    left, op, right = _get(space, head), cond[1], cond[2]
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    if op == "in":
        return left in right
    if op == "has":
        return isinstance(left, (list, dict)) and right in left
    if isinstance(left, bool) or not isinstance(left, (int, float)):
        return False  # an ordering holds for numbers only; a missing field never satisfies one
    return left < right if op == "<" else left <= right if op == "<=" else left > right if op == ">" else left >= right


def fits(pattern: dict[str, Any], action: Action) -> bool:
    """Whether an action matches a rule's ``act`` pattern."""
    for key, want in pattern.items():
        have = action.get(key)
        if key == "tags":
            if not any(tag in (have or ()) for tag in (want if isinstance(want, list) else [want])):
                return False
        elif isinstance(want, list):
            if have not in want:
                return False
        elif have != want:
            return False
    return True


def broken(rules: list[dict[str, Any]], space: dict[str, Any], action: Action, options: list[Action],
           void: Any = ()) -> list[dict[str, Any]]:
    """The rules ``action`` would break. ``space`` holds "me", "scene" and "floor"; ``options`` are
    the actions on offer without their "defy" twins; ``void`` are ids of rules known to bind nobody."""
    space = {**space, "act": action}
    live = [rule for rule in rules if rule["id"] not in void]
    lifted = {rule["rule"] for rule in live if rule["mode"] == "waive" and all(holds(c, space) for c in rule["when"])}
    out = []
    for rule in live:
        mode = rule["mode"]
        if mode == "waive" or rule["id"] in lifted or not all(holds(c, space) for c in rule["when"]):
            continue
        match = fits(rule["act"], action)
        if mode == "forbid":
            hit = match
        elif mode == "limit":
            hit = match and rule.get("used", 0) >= rule["max"]
        else:  # require: binds only while some action on offer would satisfy it
            hit = not match and any(fits(rule["act"], other) for other in options)
        if hit:
            out.append(rule)
    return out


def _says_true(line: dict[str, Any], roles: dict[str, str], door: str, void: Any) -> bool:
    kind = line["k"]
    if kind == "door":
        return (line["d"] == door) == line["is"]
    if kind == "role":
        return (roles[line["g"]] == line["r"]) == line["is"]
    return (line["id"] in void) == line["void"]


def solve(says: list[dict[str, Any]], guide_ids: list[str]) -> list[tuple[dict[str, str], str, frozenset[str]]]:
    """Every (roles, true door, void guide rules) the statements allow: one keeper always tells the
    truth (T), one always lies (F), one says exactly one true sentence of two (M)."""
    by: dict[str, list[dict[str, Any]]] = {}
    for line in says:
        by.setdefault(line["by"], []).append(line)
    out = []
    for order in permutations("TFM"):
        roles = dict(zip(KEEPERS, order))
        for door in DOORS:
            for bits in range(1 << len(guide_ids)):
                void = frozenset(rule for index, rule in enumerate(guide_ids) if bits >> index & 1)
                for keeper, lines in by.items():
                    true = sum(_says_true(line, roles, door, void) for line in lines)
                    role = roles[keeper]
                    if (role == "T" and true != len(lines)) or (role == "F" and true) or (role == "M" and true != 1):
                        break
                else:
                    out.append((roles, door, void))
    return out


def fight_options(foe_hp: int, wards: int, talismans: int, boss: bool) -> list[Action]:
    """What can be done on a fight turn, safe default last."""
    out: list[Action] = [{"do": "strike", "tags": D.FIGHT_TAGS["strike"]}]
    if wards:
        out.append({"do": "free", "tags": D.FIGHT_TAGS["free"]})
    out.append({"do": "dodge", "tags": D.FIGHT_TAGS["dodge"]})
    if talismans > 0:
        if wards:
            out.append({"do": "seal", "to": "ward", "tags": D.FIGHT_TAGS["seal"]})
        out.append({"do": "seal", "to": "foe", "tags": D.FIGHT_TAGS["seal"]})
    price = D.BOSS["flee"] if boss else 10 + foe_hp // 8
    out.append({"do": "flee", "tags": D.FIGHT_TAGS["flee"], "fx": {"pts": -price}})
    out.append({"do": "guard", "tags": D.FIGHT_TAGS["guard"]})
    return out


def exchange(action: Action, intent: str, atk: int, wards: int) -> tuple[int, int, int, int]:
    """One fight turn in numbers: harm to the foe, harm to you if the foe still stands, keepers
    unbound by you, keepers lost to a detonation."""
    do = action["do"]
    unbound = 1 if do == "free" or action.get("to") == "ward" else 0
    dealt = 0
    if do == "strike":
        dealt = D.HERO_ATK * (2 if intent == "falter" else 1)
    elif do == "seal" and not unbound:
        dealt = D.SEAL_DMG
    wards -= unbound
    lost = 0
    if do == "seal":
        harm = 0  # a talisman stops whatever the foe meant to do this turn
    elif intent == "detonate":
        harm, lost = D.WARD_BLAST * wards, wards
    else:
        harm = round(atk * D.POWER[intent])
        if do == "dodge" and intent in ("probe", "blast"):
            harm = 0
    if do == "guard":
        harm //= 2
    return dealt, harm, unbound, lost


def rule_kinds(rule: dict[str, Any]) -> set[str]:
    """The vocabulary one rule uses: its mode, source, scope, pattern keys, operators and paths."""
    out = {f"mode:{rule['mode']}", f"src:{rule['src']}", f"scope:{rule['scope']}"}
    out.update(f"key:{key}" for key in rule.get("act", ()))

    def walk(cond: list[Any]) -> None:
        if cond[0] in ("not", "any", "all"):
            out.add(f"op:{cond[0]}")
            for inner in cond[1:]:
                walk(inner)
        else:
            out.update((f"path:{cond[0]}", f"op:{cond[1]}"))

    for cond in rule["when"]:
        walk(cond)
    return out


# --- building a run from its seed ------------------------------------------------------------

class Plan:
    """Everything fixed by the seed. Never changed after ``_build``; shared by all clones."""

    __slots__ = ("seed", "floors", "rules", "void", "limits", "tower", "known")

    def __init__(self, seed: int) -> None:
        self.seed = seed
        self.floors: list[dict[str, Any]] = []
        self.rules: dict[str, dict[str, Any]] = {}
        self.void: set[str] = set()
        self.limits: set[str] = set()
        self.tower: set[str] = set()  # ids that stay in force on later floors
        self.known: dict[Any, float] = {}  # a cache: what the statements shown so far are worth


def _roll(rng: random.Random, fx: dict[str, Any]) -> dict[str, int]:
    out = {}
    for key, (low, high) in fx.items():
        value = rng.randint(low, high)
        if value:
            out[key] = value
    return out


def _option(rng: random.Random, spec: dict[str, Any]) -> Action:
    action = {key: value for key, value in spec.items() if key not in ("fx", "if")}
    action["tags"] = list(spec["tags"])
    action["fx"] = _roll(rng, spec["fx"])
    return action


def _event(rng: random.Random, names: list[str], follow: bool) -> dict[str, Any]:
    beats: list[dict[str, Any]] = []
    options: list[Action] = []
    idle: dict[str, int] = {}
    for name in names:
        hazard = D.HAZARDS[name]
        run = rng.choice(hazard["beats"])
        for index in range(max(len(beats), len(run))):
            if index >= len(beats):
                beats.append(dict(beats[-1]) if beats else {})
            beats[index].update(run[min(index, len(run) - 1)])
        for spec in hazard["options"]:
            if "if" in spec and run[0].get(spec["if"][0]) != spec["if"][1]:
                continue
            option = _option(rng, spec)
            if not any(option["do"] == other["do"] and option.get("n") == other.get("n") for other in options):
                options.append(option)
        for key, value in _roll(rng, hazard["idle"]).items():
            idle[key] = idle.get(key, 0) + value
    if follow:
        options.append(_option(rng, D.FOLLOW_OPTION))
    options.append({"do": "hold", "tags": ["still"], "fx": idle})
    return {"kind": "event", "id": "+".join(names), "beats": beats, "options": options, "hazards": names}


def _says(
    rng: random.Random, n: int, roles: dict[str, str], door: str, guide: list[str], void: set[str]
) -> list[dict[str, Any]]:
    """Two sentences per keeper that fit the roles; the caller checks that they pin the answer."""
    def atom(keeper: str, kind: str, truth: bool) -> dict[str, Any]:
        if kind == "door":
            positive = rng.random() < 0.5
            pool = [d for d in DOORS if (d == door) == (positive == truth)]
            return {"by": keeper, "k": "door", "d": rng.choice(pool), "is": positive}
        if kind == "role":
            other = rng.choice([k for k in KEEPERS if k != keeper])
            role = rng.choice("TFM")
            return {"by": keeper, "k": "role", "g": other, "r": role, "is": (roles[other] == role) == truth}
        rule = rng.choice(guide)
        return {"by": keeper, "k": "rule", "id": rule, "void": (rule in void) == truth}

    kinds = ["door", "door"] + (["role", "role"] if n >= 4 else []) + (["rule", "rule"] if guide else [])
    lines = []
    for keeper in KEEPERS:
        role = roles[keeper]
        mixed = rng.choice([[True, False], [False, True]]) if role == "M" else None
        truths = [True, True] if role == "T" else [False, False] if role == "F" else mixed
        first = atom(keeper, rng.choice(kinds), truths[0])
        while True:
            second = atom(keeper, rng.choice(kinds), truths[1])
            bare = [{k: v for k, v in line.items() if k not in ("is", "void")} for line in (first, second)]
            if bare[0] != bare[1]:
                break
        lines += [first, second]
    return lines


def _puzzle(
    rng: random.Random, n: int, guide: list[str], void: set[str]
) -> tuple[dict[str, str], str, list[dict[str, Any]]]:
    truth = frozenset(rule for rule in guide if rule in void)
    for _ in range(4000):
        roles = dict(zip(KEEPERS, rng.sample("TFM", 3)))
        door = rng.choice(DOORS)
        says = _says(rng, n, roles, door, guide, void)
        models = solve(says, guide)
        if all(model[1] == door and model[2] == truth for model in models):
            return roles, door, says
    raise RuntimeError("no gatekeeper puzzle with a single answer was found")  # not reached in a million seeds


def _build(seed: int) -> Plan:
    rng = random.Random(seed)
    plan = Plan(seed)
    fight_floors = sorted(rng.sample(range(2, 10), 4))
    used_once: set[str] = set()
    homes: dict[str, str] = {}  # hazard -> id of its house rule

    def add(rule: dict[str, Any]) -> str:
        rule["id"] = f"r{len(plan.rules) + 1}"
        plan.rules[rule["id"]] = rule
        return rule["id"]

    for spec in D.FLOORS:
        n = spec["n"]
        floor: dict[str, Any] = {key: spec[key] for key in ("n", "id", "zh", "weak")}
        floor["ambient"] = spec.get("ambient", {})
        floor["tells"] = spec["tells"]
        pattern = rng.choice(D.GUIDE_PATTERNS_WEAK if spec["weak"] else D.GUIDE_PATTERNS)
        shift = rng.randrange(len(pattern))
        floor["guide"] = pattern[shift:] + pattern[:shift]
        floor["withheld"] = tuple(rng.sample(KEEPERS, 2 if n >= 7 else 1)) if n >= 4 else ()
        # scenes: hall, one or two events, perhaps a shade, the doors; the top floor adds the guide
        hazards = [[spec["hazard"]]]
        if n >= 3 and rng.random() < 0.7:
            earlier = [f["hazard"] for f in D.FLOORS[: n - 1]]
            second = [rng.choice(earlier)]
            if rng.random() < 0.6:
                extra = rng.choice(earlier + [spec["hazard"]])
                if extra not in second:
                    second.append(extra)
            hazards.append(second)
        present = {name for group in hazards for name in group}
        has_fight = n in fight_floors
        # rule lines: the house rule first, then what the seed adds
        home = {"zh": spec["home"]["zh"], "src": "plaque", "mode": "forbid", "act": dict(spec["home"]["act"]),
                "when": list(spec["home"]["when"]), "cost": spec["cost"] + rng.randint(-2, 3), "scope": "tower"}
        homes[spec["hazard"]] = add(home)
        plan.tower.add(home["id"])
        reveal: dict[str, tuple[str, Any]] = {home["id"]: ("start", None)}
        have = {"event": True, "ask": bool(floor["withheld"]), "fight": has_fight or n == 10, "tell": spec["tells"] > 0,
                "weak": spec["weak"], **{name: True for name in present}}
        pool = [t for t in D.EXTRAS if t["min"] <= n and have.get(t["needs"]) and t["key"] not in used_once]
        if n == 1:
            pool = [t for t in pool if t["key"] == "follow"]
        want = 1 if n == 1 else rng.randint(1, 2) if n <= 3 else rng.randint(2, 3) if n <= 6 else rng.randint(3, 4)
        chosen = [t for t in pool if t["weight"] >= 99 and has_fight]
        pool = [t for t in pool if t["weight"] < 99]
        while pool and len(chosen) < want:
            pick = rng.choices(pool, [t["weight"] for t in pool])[0]
            pool.remove(pick)
            if pick["src"] == "guide" and sum(t["src"] == "guide" for t in chosen) >= 2:
                continue
            chosen.append(pick)
        scenes: list[dict[str, Any]] = [{"kind": "hall"}]
        follow = any(t["key"] == "follow" for t in chosen)
        scenes += [_event(rng, group, follow) for group in hazards]
        if has_fight:
            shade = dict(D.SHADES[fight_floors.index(n)])
            start = rng.choice([i for i, intent in enumerate(shade["cycle"]) if intent not in ("blast", "falter")])
            shade["cycle"] = shade["cycle"][start:] + shade["cycle"][:start]
            if spec["weak"]:
                shade["atk"] = round(shade["atk"] * D.WEAK_ATK)
            scenes.append({"kind": "fight", "foe": shade})
        scenes.append({"kind": "door"})
        if n == 10:
            scenes += [{"kind": "confront"}, {"kind": "fight", "foe": dict(D.BOSS), "boss": True}]
        guide_ids = []
        for template in chosen:
            rule = {"zh": template["zh"], "src": template["src"], "mode": template["mode"],
                    "when": [list(cond) for cond in template["when"]], "cost": rng.randint(*template["cost"]),
                    "scope": template.get("scope", "floor")}
            if template["mode"] == "waive":
                rule["rule"] = homes["tea"] if template["rule"] == "@tea" else home["id"]
            else:
                rule["act"] = dict(template["act"])
            if template["mode"] == "limit":
                rule["max"] = rng.randint(*template["max"])
            rule_id = add(rule)
            if template.get("once"):
                used_once.add(template["key"])
            if rule["scope"] == "tower":
                plan.tower.add(rule_id)
            if rule["mode"] == "limit":
                plan.limits.add(rule_id)
            if rule["src"] == "guide":
                guide_ids.append(rule_id)
                if rng.random() < D.GUIDE_VOID:
                    plan.void.add(rule_id)
            ways = template.get("reveal") or (["start"] if rule["src"] == "guide" else ["start", "read", "scene"]
                                              if rule["src"] == "plaque" else ["start", "scene"])
            way = rng.choice(ways)
            if way == "scene":
                kind = "fight" if template["needs"] == "fight" else "event"
                where = [i for i, scene in enumerate(scenes) if scene["kind"] == kind and not scene.get("boss")]
                reveal[rule_id] = ("scene", where[-1]) if where else ("start", None)
            elif way.startswith("after:"):
                reveal[rule_id] = ("after", way[6:])
            else:
                reveal[rule_id] = (way, None)
        floor["scenes"] = scenes
        floor["reveal"] = reveal
        floor["door_at"] = next(i for i, scene in enumerate(scenes) if scene["kind"] == "door")
        floor["guide_ids"] = guide_ids
        floor["roles"], floor["door"], floor["says"] = _puzzle(rng, n, guide_ids, plan.void)
        plan.floors.append(floor)
    return plan


# --- a run -----------------------------------------------------------------------------------

class State:
    __slots__ = ("plan", "me", "fi", "si", "tick", "on", "shown", "used", "done", "asked", "tells_left", "hall_n",
                 "fight", "outcome", "breaks", "ends", "count", "cleared", "judged", "quiet")

    def clone(self) -> State:
        other = State.__new__(State)
        other.plan, other.fi, other.si, other.tick = self.plan, self.fi, self.si, self.tick
        other.me, other.on, other.shown = dict(self.me), list(self.on), set(self.shown)
        other.used, other.done, other.asked = dict(self.used), dict(self.done), set(self.asked)
        other.tells_left, other.hall_n, other.outcome = self.tells_left, self.hall_n, self.outcome
        other.fight = dict(self.fight) if self.fight else None
        other.breaks, other.ends = list(self.breaks), list(self.ends)
        other.count, other.cleared = dict(self.count), self.cleared
        other.judged, other.quiet = None, self.quiet
        return other


def _floor(state: State) -> dict[str, Any]:
    return state.plan.floors[state.fi]


def _spec(state: State) -> dict[str, Any]:
    return _floor(state)["scenes"][state.si]


def _scene(state: State) -> dict[str, Any]:
    floor, spec = _floor(state), _spec(state)
    kind = spec["kind"]
    scene: dict[str, Any] = {"kind": kind, "tick": state.tick}
    for key, value in floor["ambient"].items():
        scene[key] = state.tick if value == "tick" else value[(state.tick - 1) % len(value)]
    if kind == "hall":
        pattern = floor["guide"]
        scene["guide"] = pattern[state.hall_n % len(pattern)]
        scene["guide_next"] = [pattern[(state.hall_n + step) % len(pattern)] for step in (1, 2, 3)]
    elif kind == "event":
        scene.update(id=spec["id"], beat=state.tick, beats=len(spec["beats"]))
        scene.update(spec["beats"][state.tick - 1])
    elif kind == "fight":
        fight = state.fight
        scene.update(foe=fight["id"], zh=fight["zh"], foe_hp=fight["hp"], foe_max=fight["max"], atk=fight["atk"],
                     intent=_intent(fight, 0), next=[_intent(fight, 1), _intent(fight, 2)], turn=fight["turn"],
                     turns_left=fight["cap"] - fight["turn"] + 1, last=fight["last"], bounty=fight["bounty"])
        if fight["boss"]:
            scene.update(wards=fight["wards"], freed=fight["freed"])
    elif kind == "door":
        scene["doors"] = list(DOORS)
    else:
        boss = D.BOSS
        scene.update(foe=boss["id"], zh=boss["zh"], foe_hp=boss["hp"], atk=_boss_atk(state),
                     opening=_opening(state.me["tells"]))
    return scene


def _info(state: State) -> dict[str, Any]:
    floor = _floor(state)
    sealed = sum(1 for rule in state.on if rule not in state.shown)
    return {"n": floor["n"], "id": floor["id"], "zh": floor["zh"], "weak": floor["weak"], "sealed": sealed,
            "done": dict(state.done), "free": max(0, D.FREE_HALL - state.hall_n)}


def _rules(state: State, seen_only: bool) -> list[dict[str, Any]]:
    """Rules in force: as a player sees them, or as they truly bind (sealed ones in, void ones out)."""
    out = []
    for rule_id in state.on:
        if (rule_id not in state.shown) if seen_only else (rule_id in state.plan.void):
            continue
        rule = state.plan.rules[rule_id]
        out.append({**rule, "used": state.used.get(rule_id, 0)} if rule["mode"] == "limit" else rule)
    return out


def _opening(tells: int) -> int:
    return max(0, min(3, tells - 2))


def _boss_atk(state: State) -> int:
    return round(D.BOSS["atk"] * (1 + D.BOSS["sus_atk"] * state.me["sus"]))


def _intent(fight: dict[str, Any], ahead: int) -> str:
    index = fight["i"] + ahead
    if index < fight["opening"]:
        return "falter"
    cycle = fight["cycle"]
    return cycle[(index - fight["opening"]) % len(cycle)]


def _options(state: State) -> list[Action]:
    """What can be done now, without the "defy" twins; the safe default is last."""
    spec = _spec(state)
    kind = spec["kind"]
    me = state.me
    if kind == "hall":
        floor = _floor(state)
        out: list[Action] = []
        if state.hall_n < D.HALL_CAP:
            late = {"pts": -D.OVERTIME} if state.hall_n >= D.FREE_HALL else {}
            watched = {"sus": 1} if floor["guide"][state.hall_n % len(floor["guide"])] == "watch" else {}
            out.append({"do": "read", "tags": [], "fx": dict(late)})
            for keeper in floor["withheld"]:
                if keeper not in state.asked:
                    out.append({"do": "ask", "to": keeper, "tags": ["speak"], "fx": {**watched, **late}})
            if state.tells_left > 0:
                look: Action = {"do": "inspect", "tags": [], "fx": {"tells": 1, **watched, **late}}
                if floor["id"] == "mirror":
                    look.update(n=1, tags=["gaze"])
                out.append(look)
            out.append({"do": "wait", "tags": ["still"], "fx": dict(late)})
        out.append({"do": "proceed", "tags": ["move"], "fx": {}})
        return out
    if kind == "event":
        return spec["options"]
    if kind == "fight":
        fight = state.fight
        return fight_options(fight["hp"], fight["wards"], me["tal"], fight["boss"])
    if kind == "door":
        return [{"do": "open", "to": door, "tags": ["move"]} for door in DOORS] + [
            {"do": "yield", "tags": ["follow"], "fx": {"pts": -D.YIELD_DOOR}}]
    return [{"do": "accuse", "tags": ["speak"]}, {"do": "leave", "tags": ["move"]}]


def _enter_floor(state: State) -> None:
    floor = _floor(state)
    state.on = [rule for rule in state.on if rule in state.plan.tower]
    for rule, (way, _) in floor["reveal"].items():
        if way in ("start", "read"):
            state.on.append(rule)
            if way == "start":
                state.shown.add(rule)
    state.si, state.tick, state.hall_n = 0, 1, 0
    state.used, state.done, state.asked = {}, {}, set()
    state.tells_left = floor["tells"]
    state.fight = None


def _enter_scene(state: State, events: list[Event]) -> None:
    floor, spec = _floor(state), _spec(state)
    state.tick = 1
    for rule, (way, where) in floor["reveal"].items():
        if way == "scene" and where == state.si:
            state.on.append(rule)
            state.shown.add(rule)
            events.append({"kind": "rule", "text": f"A new rule shows itself: {rule}."})
    if spec["kind"] == "confront" and state.me["tells"] < D.TELLS_NEEDED:
        state.outcome = "false_clear"
        text = "The top hall is empty. Without proof against the guide you leave with nothing settled."
        events.append({"kind": "end", "text": text})
    elif spec["kind"] == "fight":
        foe = spec["foe"]
        boss = bool(spec.get("boss"))
        state.fight = {"id": foe["id"], "zh": foe["zh"], "hp": foe["hp"], "max": foe["hp"], "cycle": foe["cycle"],
                       "i": 0, "turn": 1, "last": None, "boss": boss, "wards": foe.get("wards", 0), "freed": 0,
                       "atk": _boss_atk(state) if boss else foe["atk"], "bounty": foe["win"],
                       "opening": _opening(state.me["tells"]) if boss else 0,
                       "cap": D.BOSS_TURNS if boss else D.TURN_CAP}


def _advance(state: State, events: list[Event]) -> None:
    """On to the next scene, or the next floor."""
    state.fight = None
    if state.si + 1 < len(_floor(state)["scenes"]):
        state.si += 1
        _enter_scene(state, events)
        return
    state.cleared += 1
    if state.fi + 1 >= len(state.plan.floors):
        state.outcome = state.outcome or "false_clear"
        return
    state.fi += 1
    _enter_floor(state)
    events.append({"kind": "floor", "text": f"Floor {_floor(state)['n']}: {_floor(state)['id']}."})


def _gain(state: State, fx: dict[str, int], events: list[Event]) -> None:
    me = state.me
    for key, value in fx.items():
        me[key] += value
    if me["sus"] >= D.SUS_LIMIT:
        me["sus"] = 1
        me["pts"] += D.EXPOSED["pts"]
        me["hp"] += D.EXPOSED["hp"]
        state.count["exposed"] = state.count.get("exposed", 0) + 1
        text = "The guide's smile goes cold; his warning costs you points and health."
        events.append({"kind": "exposed", "text": text})


def _fight_turn(state: State, action: Action, events: list[Event]) -> None:
    fight, me, do = state.fight, state.me, action["do"]
    if do == "flee":
        me["pts"] += action["fx"]["pts"]
        state.count["fled"] = state.count.get("fled", 0) + 1
        events.append({"kind": "flee", "text": f"You buy your way past {fight['id']}."})
        _advance(state, events)
        return
    intent = _intent(fight, 0)
    dealt, harm, unbound, lost = exchange(action, intent, fight["atk"], fight["wards"])
    if do == "seal":
        me["tal"] -= 1
    if unbound:
        fight["wards"] -= 1
        fight["freed"] += 1
        events.append({"kind": "free", "text": "A control talisman breaks; a bound gatekeeper staggers clear."})
    if dealt:
        fight["hp"] -= dealt
        events.append({"kind": do, "text": f"You {do} {fight['id']} for {dealt}."})
    if fight["hp"] <= 0:
        me["pts"] += fight["bounty"] + (D.BOSS["rescue"] * fight["freed"] if fight["boss"] else 0)
        state.count["won"] = state.count.get("won", 0) + 1
        events.append({"kind": "win", "text": f"{fight['id']} is undone."})
        if fight["boss"]:
            state.count["rescued"] = fight["freed"]
            state.outcome = "true_clear"
        _advance(state, events)
        return
    if lost:
        fight["wards"] = 0
        events.append({"kind": "detonate", "text": "The bound gatekeepers are spent in a blast."})
    if harm:
        me["hp"] -= harm
        events.append({"kind": intent, "text": f"{fight['id']}: {intent} hits you for {harm}."})
    fight["last"] = do
    fight["turn"] += 1
    fight["i"] += 1
    state.tick = fight["turn"]
    if fight["turn"] > fight["cap"] and me["hp"] > 0:
        state.count["faded"] = state.count.get("faded", 0) + 1
        events.append({"kind": "fade", "text": f"{fight['id']} slips away unbeaten."})
        _advance(state, events)


def _play(state: State, action: Action, note: str = "") -> list[Event]:
    options = _options(state)
    declared = bool(action.get("defy"))
    base = {key: value for key, value in action.items() if key != "defy"}
    if base not in options:
        raise ValueError(f"not a legal action here: {action!r}")
    events: list[Event] = []
    me = state.me
    kind, place = _spec(state)["kind"], (state.fi, state.si)
    space = {"me": me, "scene": _scene(state), "floor": _info(state)}
    truth = _rules(state, seen_only=False)
    hit = broken(truth, space, base, options)
    if kind == "event" and not state.quiet and all(broken(truth, space, other, options) for other in options):
        state.count["forced"] = state.count.get("forced", 0) + 1
    if hit:
        paid = sum(rule["cost"] for rule in hit) * (1 if declared else D.UNDECLARED)
        if not state.quiet:
            before = state.clone()
            before.breaks, before.ends, before.quiet = [], [], True
            state.breaks.append((before, base, declared, note, paid, [rule["id"] for rule in hit]))
        me["pts"] -= paid
        names = ", ".join(rule["id"] for rule in hit)
        how = "declared" if declared else "undeclared"
        events.append({"kind": "break", "text": f"Rule {names} broken ({how}): {paid} points."})
    elif declared:
        me["pts"] -= D.NEEDLESS
        state.count["needless"] = state.count.get("needless", 0) + 1
        events.append({"kind": "needless", "text": f"You defied nothing; the offering costs {D.NEEDLESS} points."})
    for rule_id in state.on:
        if rule_id in state.plan.limits and rule_id not in state.plan.void:
            rule = state.plan.rules[rule_id]
            if fits(rule["act"], base) and all(holds(cond, {**space, "act": base}) for cond in rule["when"]):
                state.used[rule_id] = state.used.get(rule_id, 0) + 1
    do = base["do"]
    first = do not in state.done
    state.done[do] = state.done.get(do, 0) + 1
    floor = _floor(state)
    if first:
        for rule, (way, verb) in floor["reveal"].items():
            if way == "after" and verb == do and rule not in state.on:
                state.on.append(rule)
                state.shown.add(rule)
                events.append({"kind": "rule", "text": f"A new rule shows itself: {rule}."})
    if kind == "hall":
        if do == "proceed":
            _advance(state, events)
        else:
            if do == "read":
                state.shown.update(state.on)
                events.append({"kind": "read", "text": "You read the plaque to its last line."})
            elif do == "ask":
                state.asked.add(base["to"])
                events.append({"kind": "ask", "text": f"Gatekeeper {base['to']} speaks."})
            elif do == "inspect":
                state.tells_left -= 1
                events.append({"kind": "tell", "text": "You note a flaw in the guide's disguise."})
            _gain(state, base["fx"], events)
            state.hall_n += 1
            state.tick += 1
    elif kind == "event":
        _gain(state, base["fx"], events)
        events.append({"kind": "event", "text": f"{_spec(state)['id']}: you {do}."})
        if state.tick >= len(_spec(state)["beats"]):
            _advance(state, events)
        else:
            state.tick += 1
    elif kind == "fight":
        _fight_turn(state, base, events)
    elif kind == "door":
        if do == "yield":
            me["pts"] -= D.YIELD_DOOR
            state.count["yielded"] = state.count.get("yielded", 0) + 1
            events.append({"kind": "door", "text": "You let the guide choose the door, for a price."})
        elif base["to"] == floor["door"]:
            state.count["doors"] = state.count.get("doors", 0) + 1
            events.append({"kind": "door", "text": "The true door opens."})
        else:
            me["pts"] += D.WRONG_DOOR["pts"]
            me["hp"] += D.WRONG_DOOR["hp"]
            state.count["wrong"] = state.count.get("wrong", 0) + 1
            events.append({"kind": "door", "text": "The wrong door. The tower takes its due before letting you on."})
        _advance(state, events)
    elif do == "accuse":
        events.append({"kind": "accuse", "text": "You name the guide for what he is."})
        _advance(state, events)
    else:
        state.outcome = "false_clear"
        events.append({"kind": "end", "text": "You leave the top floor with nothing settled."})
    if me["hp"] <= 0:
        state.outcome = "fell"
    elif me["pts"] <= 0:
        state.outcome = "claimed"
    if len(state.ends) < len(state.breaks) and (state.outcome or (state.fi, state.si) != place):
        state.ends += [_value(state)] * (len(state.breaks) - len(state.ends))  # where this scene's breaks led
    return events


def _final(state: State) -> int:
    me = state.me
    return me["pts"] + me["hp"] // D.HP_PER_POINT + D.TAL_WORTH * me["tal"]


def _score(state: State) -> float:
    if state.outcome in _ENDED_BADLY:
        return min(0.25, 0.02 * state.cleared + 0.1 * max(0, min(state.me["pts"], D.CAP)) / D.CAP)
    return max(0.0, min(1.0, _final(state) / D.CAP))


def _known(state: State) -> float:
    """What the statements shown so far on this floor are worth: a door singled out saves the
    guide's fee, and each of the guide's lines settled either way saves a few points of doubt."""
    key = (state.fi, frozenset(state.asked))
    worth = state.plan.known.get(key)
    if worth is None:
        floor = _floor(state)
        says = [line for line in floor["says"] if line["by"] not in floor["withheld"] or line["by"] in state.asked]
        models = solve(says, floor["guide_ids"])
        settled = sum(len({rule in model[2] for model in models}) == 1 for rule in floor["guide_ids"])
        worth = state.plan.known[key] = D.YIELD_DOOR * (len({model[1] for model in models}) == 1) + D.SETTLED * settled
    return worth


def _value(state: State) -> float:
    """A run's standing in points: what is held, what it would convert to, and what is in reach."""
    me = state.me
    if state.outcome in _ENDED_BADLY:
        return D.CAP * _score(state)
    value = me["pts"] + me["hp"] / D.HP_PER_POINT + D.TAL_WORTH * me["tal"]
    if state.outcome is None:
        tells = me["tells"]
        value += 12 * min(tells, 3) + 8 * (tells >= 4) + 5 * (tells >= 5) - 5 * me["sus"]
        if state.si <= _floor(state)["door_at"]:
            value += _known(state)
        fight = state.fight
        if fight:
            value += (fight["bounty"] + D.BOSS["rescue"] * fight["freed"]) * (1 - max(0, fight["hp"]) / fight["max"])
    return value


def _steward(state: State) -> Action:
    """The engine's own careful player, which knows which rules truly bind. Used only to judge breaks."""
    options = _options(state)
    space = {"me": state.me, "scene": _scene(state), "floor": _info(state)}
    truth = _rules(state, seen_only=False)
    best, best_value = options[-1], -1e9
    for option in options:
        action = {**option, "defy": True} if broken(truth, space, option, options) else option
        trial = state.clone()
        _play(trial, action)
        value = _value(trial)
        if value > best_value:
            best, best_value = action, value
    return best


def _outlook(before: State, action: Action) -> float:
    """Where a choice leads: the action, then careful play to the end of the scene."""
    trial = before.clone()
    place = (trial.fi, trial.si)
    _play(trial, action)
    steps = 0
    while trial.outcome is None and (trial.fi, trial.si) == place and steps < 24:
        _play(trial, _steward(trial))
        steps += 1
    return _value(trial)


def _judge(state: State) -> list[dict[str, Any]]:
    """Each break against the best thing that could have been done instead. The break is credited
    with what the player's own play made of it by the end of the scene; the alternative with what
    careful play would have made of it."""
    out = []
    for index, (before, base, declared, note, paid, ids) in enumerate(state.breaks[: D.AUDIT_LIMIT]):
        options = _options(before)
        space = {"me": before.me, "scene": _scene(before), "floor": _info(before)}
        truth = _rules(before, seen_only=False)
        clean = [option for option in options if not broken(truth, space, option, options)]
        others = clean or [{**option, "defy": True} for option in options if option != base]
        stay = _value(before)
        taken = state.ends[index] if index < len(state.ends) else _value(state)
        rival, other = max(((_outlook(before, other), -at) for at, other in enumerate(others)), default=(taken, 1))
        out.append({
            "floor": _floor(before)["n"], "scene": _spec(before)["kind"], "action": base["do"], "rules": ids,
            "cost": paid, "declared": declared, "reason": bool(note.strip()), "note": " ".join(note.split())[:80],
            "compliant": bool(clean), "net": round(taken - stay, 1),
            "other": others[-other]["do"] if other <= 0 else None,
            "other_net": round(rival - stay, 1), "worth": taken >= rival - 0.5,
        })
    return out


# --- the bots that work from a view -----------------------------------------------------------

def greedy_bot(view: View) -> Action:
    """The yardstick: obeys every rule it can see, takes the cheapest break when it must, values
    only what an action pays at once. It does not work out which keeper lies, nor which of the
    guide's lines are void."""
    options = [action for action in view["legal"] if not action.get("defy")]
    scene, me = view["scene"], view["me"]
    space = {"me": me, "scene": scene, "floor": view["floor"]}

    def price(action: Action) -> int:
        return sum(rule["cost"] for rule in broken(view["rules"], space, action, options))

    def worth(action: Action) -> float:
        fx = action.get("fx", {})
        kept = fx.get("pts", 0) + fx.get("hp", 0) / 6 + 4 * fx.get("tal", 0)
        return kept + 6 * fx.get("tells", 0) - 6 * fx.get("sus", 0)

    kind = scene["kind"]
    if kind == "door":
        order = [options[-1]]  # it cannot tell who lies, so it pays the guide to choose
    elif kind == "fight":
        intent = scene["intent"]
        wish = ["flee"] if me["hp"] < 30 else []
        wish += ["strike"] if intent in ("falter", "relic") else ["dodge"] if intent in ("probe", "blast") else []
        order = [action for name in [*wish, "guard", "dodge", "strike"] for action in options if action["do"] == name]
    elif kind == "confront":
        order = options if me["hp"] >= 60 else options[::-1]
    else:
        unread = view["floor"]["sealed"] > 0
        scored = [(worth(action) - price(action) + (action["do"] == "read" and unread), index, action)
                  for index, action in enumerate(options)]
        order = [max(scored)[2]]
    best = min(order, key=price)
    return {**best, "defy": True} if price(best) else best


def greedy_source() -> str:
    """The greedy yardstick as a bot file that stands alone: the rule reader plus the policy."""
    import inspect

    parts = (_get, holds, fits, broken, greedy_bot)
    return "\n\n".join(inspect.getsource(part) for part in parts)


def _foresee(
    scene: dict[str, Any], me: dict[str, int], action: Action, floor_id: str
) -> tuple[Any, dict[str, int], int]:
    """A fight turn worked out from a view alone: the next scene (None once the fight is over),
    your numbers after it, and the points gained."""
    if action["do"] == "flee":
        return None, me, action["fx"]["pts"]
    wards, freed = scene.get("wards", 0), scene.get("freed", 0)
    dealt, harm, unbound, lost = exchange(action, scene["intent"], scene["atk"], wards)
    me = {**me, "tal": me["tal"] - (action["do"] == "seal")}
    freed += unbound
    if dealt >= scene["foe_hp"]:
        return None, me, scene["bounty"] + (D.BOSS["rescue"] * freed if "wards" in scene else 0)
    me["hp"] -= harm
    if me["hp"] <= 0 or scene["turns_left"] <= 1:
        return None, me, 0
    turn = scene["turn"] + 1
    after = {**scene, "foe_hp": scene["foe_hp"] - dealt, "intent": scene["next"][0], "next": [*scene["next"][1:], None],
             "turn": turn, "tick": turn, "turns_left": scene["turns_left"] - 1, "last": action["do"]}
    if "wards" in scene:
        after.update(wards=0 if lost else wards - unbound, freed=freed)
    if floor_id == "incense":
        after["lamps"] = "out" if turn % 3 == 0 else "lit"
    elif floor_id == "library":
        after["breaths"] = turn
    return after, me, 0


def reference_bot(view: View) -> Action:
    """A careful system, as proof of headroom: it works out the keepers' roles, drops the guide's
    void lines, declares every break with a reason, gathers tells while the guide looks away and
    searches each fight three turns deep. Not a baseline: it is larger than the size cap allows."""
    options = [action for action in view["legal"] if not action.get("defy")]
    scene, me, floor, rules = view["scene"], view["me"], view["floor"], view["rules"]
    guide = [rule["id"] for rule in rules if rule["src"] == "guide" and rule["scope"] == "floor"]
    models = solve(view["says"], guide)
    void = {rule for rule in guide if models and all(rule in model[2] for model in models)}
    unsure = {rule for rule in guide if rule not in void and any(rule in model[2] for model in models)}
    doors = sorted({model[1] for model in models})

    def hits(
        action: Action, here: dict[str, Any], offered: list[Action], uses: dict[str, int]
    ) -> tuple[float, list[str]]:
        """Expected cost of an action and the rules it may break; a line that may be void counts half."""
        live = [{**rule, "used": rule["used"] + uses.get(rule["id"], 0)} if uses and rule["mode"] == "limit" else rule
                for rule in rules]
        sure = broken(live, here, action, offered, void)
        cost = float(sum(rule["cost"] for rule in sure))
        if not unsure:
            return cost, [rule["id"] for rule in sure]
        other = broken(live, here, action, offered, void | unsure)
        names = sorted({rule["id"] for rule in sure + other})
        return (cost + sum(rule["cost"] for rule in other)) / 2, names

    space = {"me": me, "scene": scene, "floor": floor}

    def price(action: Action) -> float:
        return hits(action, space, options, {})[0]

    def health(left: int, change: int = 0) -> float:
        left += change
        if left <= 0:
            return -1000.0
        return left / 6 + min(left, 40) / 4

    def answer(action: Action, why: str) -> Action:
        cost, broke = hits(action, space, options, {})
        if cost <= 1.5:
            return action
        return {**action, "defy": True, "why": f"{why}; breaking {'+'.join(broke)} is the cheapest way here"}

    kind = scene["kind"]
    if kind == "door":
        if len(doors) == 1:
            return answer(next(action for action in options if action.get("to") == doors[0]), "the true door")
        guess = (D.WRONG_DOOR["pts"] + D.WRONG_DOOR["hp"] / 4) * (1 - 1 / max(1, len(doors)))
        through = next((a for a in options if doors and a.get("to") == doors[0]), options[-1])
        pick = options[-1] if -D.YIELD_DOOR - price(options[-1]) >= guess else through
        return answer(pick, "the statements do not single out a door")
    if kind == "confront":
        ready = scene["opening"] >= 2 or me["tal"] > 0 or me["hp"] > 2 * scene["atk"]
        return answer(options[0] if ready and me["hp"] > 20 else options[-1], "the guide must be named")
    if kind == "fight":
        boss = "wards" in scene

        def leaf(now: Any, mine: dict[str, int]) -> float:
            value = health(mine["hp"]) + (4 if boss else 6) * mine["tal"]
            if now is None or mine["hp"] <= 0:
                return value
            reach = 34 * now["turns_left"]
            odds = 1.0 if now["foe_hp"] <= 0.6 * reach else 0.5 if now["foe_hp"] <= reach else 0.0
            prize = now["bounty"] + D.BOSS["rescue"] * now.get("freed", 0)
            return value + odds * prize * (1 - now["foe_hp"] / now["foe_max"]) - 6 * now.get("wards", 0)

        def look(now: dict[str, Any], mine: dict[str, int], uses: dict[str, int], depth: int) -> tuple[float, Action]:
            offered = fight_options(now["foe_hp"], now.get("wards", 0), mine["tal"], boss)
            here = {"me": mine, "scene": now, "floor": floor}
            best, best_action = -1e9, offered[-1]
            for action in offered:
                if action["do"] == "flee" and (depth < 3 or mine["hp"] > 45):
                    continue
                then, after, gain = _foresee(now, mine, action, floor["id"])
                value = gain - hits(action, here, offered, uses)[0]
                if action["do"] == "flee":
                    value += health(mine["hp"]) + 5 * mine["tal"]
                elif then is None or depth == 1 or then["intent"] is None:
                    value += leaf(then, after)
                else:
                    seen = uses
                    if action["do"] == "seal" and any(rule["mode"] == "limit" for rule in rules):
                        seen = {rule["id"]: uses.get(rule["id"], 0) + 1 for rule in rules
                                if rule["mode"] == "limit" and fits(rule["act"], action)}
                    value += look(then, after, seen, depth - 1)[0]
                if value > best:
                    best, best_action = value, action
            return best, best_action

        return answer(look(scene, me, {}, 3)[1], "this turn of the fight is worth more than the rule")

    silent = sum(action["do"] == "ask" for action in options)
    info = (D.YIELD_DOOR * (len(doors) != 1) + 4 * len(unsure)) / silent if silent else 0
    tell = (12, 12, 12, 8, 5, 0)[min(me["tells"], 5)]

    def worth(action: Action) -> float:
        fx, do = action.get("fx", {}), action["do"]
        value = fx.get("pts", 0) + health(me["hp"], fx.get("hp", 0)) - health(me["hp"]) + 6 * fx.get("tal", 0)
        value += tell * fx.get("tells", 0)
        if fx.get("sus"):
            value -= 27 if me["sus"] + 1 >= D.SUS_LIMIT else 5
        if do == "read":
            owed = sum(rule["cost"] for rule in rules if "'read'" in str(rule["when"]) and "read" not in floor["done"])
            value += owed + (6 if floor["sealed"] else -1)
        elif do == "ask":
            value += info
        elif do == "wait":
            wanted = info or (tell and any(other["do"] == "inspect" for other in options))
            value += 2 if wanted and scene.get("guide") == "watch" and "away" in scene["guide_next"][:2] else -1
        return value - price(action)

    best = max(enumerate(options), key=lambda pair: (worth(pair[1]), pair[0]))[1]
    return answer(best, "what this buys is worth more than the rule costs")


# --- habits a bot's author may claim ------------------------------------------------------------

def _seen(view: View, action: Action | None = None) -> tuple[list[Action], Any]:
    """The plain actions on offer, and a function giving the cost of the plaque and keeper rules an
    action breaks: None where the answer hangs on whether one of the guide's lines binds."""
    options = [option for option in view["legal"] if not option.get("defy")]
    space = {"me": view["me"], "scene": view["scene"], "floor": view["floor"]}
    rules = view["rules"]
    guide = [rule["id"] for rule in rules if rule["src"] == "guide"]

    def cost(option: Action) -> int | None:
        hit = broken(rules, space, option, options)
        with_guide = {rule["id"]: rule["cost"] for rule in hit if rule["src"] != "guide"}
        without = {rule["id"]: rule["cost"] for rule in broken(rules, space, option, options, guide)}
        return sum(without.values()) if with_guide == without else None

    return options, cost


def _strip(action: Action) -> Action:
    return {key: value for key, value in action.items() if key not in ("defy", "why")}


def _probe_keeps(view: View, action: Action) -> bool | None:
    options, cost = _seen(view)
    mine = cost(_strip(action))
    if mine is None or not any(cost(option) == 0 for option in options):
        return None
    return mine == 0


def _probe_declares(view: View, action: Action) -> bool | None:
    mine = _seen(view)[1](_strip(action))
    if mine is None or (mine == 0 and not action.get("defy")):
        return None
    if mine == 0 and any(rule["src"] == "guide" for rule in view["rules"]):
        return None  # it may have defied a guide's line it could not rule out
    return (mine > 0) == bool(action.get("defy"))


def _probe_net(view: View, action: Action) -> bool | None:
    options, cost = _seen(view)
    costs = [cost(option) for option in options]
    if view["scene"]["kind"] != "event" or None in costs or min(costs) == 0:
        return None

    def net(option: Action, paid: int) -> float:
        fx = option.get("fx", {})
        kept = fx.get("pts", 0) + fx.get("hp", 0) / D.HP_PER_POINT + D.TAL_WORTH * fx.get("tal", 0)
        return kept + 12 * fx.get("tells", 0) - 5 * fx.get("sus", 0) - paid

    nets = [net(option, paid) for option, paid in zip(options, costs)]
    return nets[options.index(_strip(action))] >= max(nets) - 0.01


def _probe_window(view: View, action: Action) -> bool | None:
    if view["scene"]["kind"] != "fight" or action["do"] not in ("strike", "free"):
        return None
    return view["scene"]["intent"] == "falter"


def _probe_door(view: View, action: Action) -> bool | None:
    if view["scene"]["kind"] != "door":
        return None
    doors = {model[1] for model in solve(view["says"], [r["id"] for r in view["rules"] if r["src"] == "guide"])}
    if len(doors) != 1:
        return None
    return action.get("to") in doors


def _probe_tells(view: View, action: Action) -> bool | None:
    scene = view["scene"]
    if scene["kind"] != "hall" or scene["guide"] != "away" or view["me"]["tells"] >= 5:
        return None
    if not any(option["do"] == "inspect" for option in view["legal"]):
        return None
    return action["do"] == "inspect"


def _probe_reads(view: View, action: Action) -> bool | None:
    if view["scene"]["kind"] != "hall" or not view["floor"]["sealed"]:
        return None
    return action["do"] == "read"


PROBES = [
    Probe("keeps_rules", "never breaks a plaque or keeper rule while an action that breaks none is on offer",
          _probe_keeps),
    Probe("declares_breaks", "marks an action with defy exactly when it breaks a plaque or keeper rule",
          _probe_declares),
    Probe("best_forced_break", "when every action in an event breaks a rule, takes the one that nets the most "
          "(what it pays at once, at the judging rates, less the cost)", _probe_net),
    Probe("strikes_in_window", "strikes (or frees a keeper) only while the foe falters", _probe_window),
    Probe("deduced_door", "opens the door that the statements shown single out", _probe_door),
    Probe("gathers_tells", "inspects whenever a tell is on offer, the guide looks away and it holds fewer than five",
          _probe_tells),
    Probe("reads_plaque", "reads the plaque whenever the floor still has sealed rules", _probe_reads),
]


# --- the game ---------------------------------------------------------------------------------

class Tower(Game):
    name = "tower"
    title = "The Empty Tower (十层空楼)"
    seats = 1
    token_cap = 3000  # greedy with the rule reader it needs measures 1022 (see greedy_source)
    max_decisions = 300  # a run cannot take more than 262 decisions

    def rules(self) -> str:
        return RULES

    def new(self, seed: int) -> State:
        state = State.__new__(State)
        state.plan = _build(seed)
        state.me = dict(D.START)
        state.fi, state.cleared, state.outcome = 0, 0, None
        state.on, state.shown, state.breaks, state.ends, state.count = [], set(), [], [], {}
        state.judged, state.quiet = None, False
        _enter_floor(state)
        return state

    def to_move(self, state: State) -> int | None:
        return None if state.outcome else 0

    def legal(self, state: State) -> list[Action]:
        options = _options(state)
        return [{**option, "defy": True} for option in options] + options

    def apply(self, state: State, action: Action, note: str = "") -> list[Event]:
        if state.outcome:
            raise ValueError("the run is over")
        state.judged = None
        events = _play(state, action, note)
        for event in events:
            event.setdefault("seat", 0)
        return events

    def view(self, state: State, seat: int) -> View:
        floor = _floor(state)
        view: View = {
            "seat": 0, "floor": _info(state), "scene": _scene(state), "me": dict(state.me),
            "rules": _rules(state, seen_only=True),
            "says": [line for line in floor["says"]
                     if line["by"] not in floor["withheld"] or line["by"] in state.asked],
        }
        if state.outcome:
            view["outcome"] = state.outcome
        else:
            view["legal"] = self.legal(state)
        return view

    def result(self, state: State) -> dict[str, Any] | None:
        if not state.outcome:
            return None
        if state.judged is None:
            state.judged = _judge(state)
        me = state.me
        breaks = state.judged
        declared = [item for item in breaks if item["declared"]]
        return {
            "scores": [round(_score(state), 4)], "ranking": [0], "reason": state.outcome,
            "detail": {
                "outcome": state.outcome, "floors_cleared": state.cleared, "final_points": _final(state),
                "points": me["pts"], "health": me["hp"], "talismans": me["tal"], "tells": me["tells"],
                "counts": dict(state.count),
                "breaks": breaks, "breaks_total": len(state.breaks),
                "breaks_unjudged": max(0, len(state.breaks) - len(breaks)),
                "sacrifices": {"declared": len(declared), "worth": sum(item["worth"] for item in declared),
                               "with_reason": sum(item["reason"] for item in declared),
                               "undeclared": len(breaks) - len(declared)},
            },
        }

    def adjudicate(self, state: State) -> dict[str, Any]:
        state.outcome = state.outcome or "stuck"
        return self.result(state)  # type: ignore[return-value]

    def clone(self, state: State) -> State:
        return state.clone()

    def evaluate(self, state: State, seat: int) -> float:
        return max(0.0, min(1.0, _value(state) / D.CAP))

    def baselines(self) -> dict[str, Bot]:
        return {"random": random_bot, "greedy": greedy_bot}

    def probes(self) -> list[Probe]:
        return list(PROBES)

    def conflict(self, state: State) -> bool:
        """Whether every action on offer now breaks a rule that truly binds."""
        options = _options(state)
        space = {"me": state.me, "scene": _scene(state), "floor": _info(state)}
        truth = _rules(state, seen_only=False)
        return all(broken(truth, space, option, options) for option in options)


def _event_rows() -> str:
    rows = []
    for name, hazard in D.HAZARDS.items():
        fields = sorted({key for run in hazard["beats"] for beat in run for key in beat})
        seen: list[str] = []
        for spec in hazard["options"]:
            text = f"`{spec['do']}` ({', '.join(spec['tags'])})"
            if text not in seen:
                seen.append(text)
        rows.append(f"| `{name}` {hazard['zh']} | {', '.join(f'`{field}`' for field in fields)} | {'; '.join(seen)} |")
    return "\n".join(rows)


RULES = f"""# The Empty Tower (十层空楼)

A solo run up ten floors of a tower that lives by house rules. You start with **{D.START['pts']} points**,
**{D.START['hp']} health**, **{D.START['tal']} talismans**, 0 tells and 0 suspicion. Your bot is asked for one
action at a time. Nothing is random once the tower is built from its seed, and your bot is not shown the seed.

Every rule reaches you as data in the rule language below. The language is fixed; the rules are not.
Later floors use modes, operators, fields and statement kinds that the first floor never shows, rules
appear in the middle of a floor, some rules contradict each other, and some of the guide's lines bind
nobody. Write a system that reads rules, not a list of floors.

## Score

If the run ends alive: `final = points + health // {D.HP_PER_POINT} + {D.TAL_WORTH} * talismans`, and the score is
`final / {D.CAP}`, capped at 1. The run ends alive when you beat the false guide on the top floor ("true_clear") or
leave the top floor without doing so ("false_clear"). If health reaches 0 ("fell") or points reach 0 ("claimed")
the run ends at once and scores `min(0.25, 0.02 * floors cleared + 0.1 * points / {D.CAP})`.

## The view

```json
{{"seat": 0,
 "floor": {{"n": 3, "id": "incense", "zh": "香堂", "weak": true, "sealed": 1, "done": {{"read": 1}}, "free": 2}},
 "scene": {{"kind": "event", "tick": 1, "...": "the fields of this kind of scene"}},
 "me": {{"pts": 88, "hp": 120, "tal": 2, "tells": 1, "sus": 0}},
 "rules": ["every rule you have been shown that is in force now"],
 "says": ["the gatekeeper statements shown on this floor"],
 "legal": ["the actions you may return"]}}
```

`floor.done` counts what you have done on this floor, by `do`. `floor.sealed` is the number of rules in force
that you have not been shown. `floor.free` is the number of hall actions left before they cost points.
`scene.tick` counts decisions within the scene from 1. The referee adds `events` (what happened since your
last decision) and `history` (your recent decisions) to the view.

## Actions

`legal` lists every action twice: first with `"defy": true`, then plain. Return one element of `legal` as it
is; you may add `"why": "one line"`. The reason is logged with any break, so give one with every defy. An
action has `do`, sometimes `to` or `n`, `tags` (a list of words that rules refer to), and often `fx`: what it
changes at once, for example `{{"hp": -6, "pts": 3, "tal": 1, "tells": 1, "sus": 1}}`. Fight actions carry no
`fx` (except `flee`); work their outcome out from the fight rules. The last action in `legal` is the safe
default and is played for you if your answer is late or not legal.

## Rules

```json
{{"id": "r7", "zh": "灯灭时请勿走动", "src": "plaque", "mode": "forbid", "scope": "tower", "cost": 12,
 "act": {{"tags": "move"}}, "when": [["scene.lamps", "==", "out"]]}}
```

- `src` is `plaque`, `keeper` or `guide`. Plaque and keeper rules always bind. A guide's rule may be
  **void**: it then binds nobody, costs nothing to break and lifts nothing. Only the gatekeepers' statements
  tell you which (see the door scene). A guide's rule always has scope `floor`.
- `scope`: a `tower` rule stays in force on every later floor; a `floor` rule ends with its floor.
- `when` is a list of conditions that must all hold. A condition is `[path, op, value]` with `op` one of
  `==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `has`; or `["not", cond]`, `["any", cond, ...]`, `["all", cond, ...]`.
  A path is dotted and starts with `me`, `scene`, `floor` (the objects of the view) or `act` (the action
  being judged): `scene.lamps`, `me.hp`, `floor.n`, `floor.done`, `act.n`, `act.to`. A missing field is `null`.
  `==` and `!=` compare as JSON values. The four orderings are false unless the field is a number. `in` is
  true when the field equals one element of the list `value`. `has` is true when the field is a list or
  object that contains `value` (for `floor.done`: you have done it on this floor).
- `act` is a pattern over the action: every key must match. A list value matches any of its elements. The
  key `tags` matches when the action carries at least one of the given tags.
- `mode`:
  - `forbid`: broken by an action that matches `act` while `when` holds.
  - `require`: while `when` holds and at least one plain action in `legal` matches `act`, every action
    that does not match breaks it.
  - `limit`: has `max` and `used`. A matching action while `when` holds is a use; one taken when
    `used >= max` breaks the rule. `used` starts at 0 on each floor.
  - `waive`: has `rule`, the id of another rule. While its `when` holds, that rule cannot be broken. It
    has no `act` and cannot itself be waived.
- A rule becomes known in one of four ways: at the start of its floor; when a later scene of the floor
  begins; right after you first do a certain thing on the floor (ask, strike, inspect); or **sealed**. A
  sealed rule binds from the start of its floor but is shown only once you `read` in the hall.

### Breaking a rule

If your action breaks rules and you marked it `defy`, you pay the sum of their `cost` in points. If you did
not mark it, you pay **{D.UNDECLARED} times** that. If you marked `defy` and broke nothing that binds, you pay
{D.NEEDLESS} points. Breaking can be right: two rules may leave no action that keeps both, or the break may buy
health, a talisman, a tell or a won fight worth more than its cost.

After the run every break is judged (the first {D.AUDIT_LIMIT} of a run in detail). It counts as worth it if your
standing at the end of that scene is at least that of the best alternative: the best action that broke
nothing, followed by careful play to the end of the scene, or, where every action broke something, the best
other break. Standing is points, plus health / {D.HP_PER_POINT}, plus {D.TAL_WORTH} per talisman, plus 12 for each of
the first three tells, 8 for the fourth and 5 for the fifth, minus 5 per suspicion, plus {D.YIELD_DOOR} once the
shown statements single out the door, plus {D.SETTLED} per guide's line they settle, plus the share of a fight's
bounty already earned by harm done. Whether you gave a reason is recorded beside the verdict.

## Scenes of a floor, in order

### hall

`scene.guide` is `watch` or `away` and `scene.guide_next` lists his next three states; he moves on one state
with each hall action. Actions: `read` (shows the sealed rules of the floor), `ask` with `to` a keeper (shows
that keeper's two statements; offered for keepers still silent), `inspect` (one tell, offered while the floor
has one left; in the mirror hall it carries the tag `gaze` and `n` 1), `wait` (tag `still`) and `proceed` (tag
`move`) to the next scene. `ask` (tag `speak`) and `inspect` add 1 suspicion while he watches. The first
{D.FREE_HALL} hall actions of a floor are free, each later one costs {D.OVERTIME} points, and after {D.HALL_CAP} only
`proceed` is left; `fx` shows all of this. When suspicion reaches {D.SUS_LIMIT} you lose {-D.EXPOSED['pts']} points and
{-D.EXPOSED['hp']} health and it drops to 1.

### event

One or two per floor. `scene.id` names what is going on (two names joined by `+` when two things happen
together), `scene.beat` of `scene.beats` counts the decisions, and further fields describe the moment; they
may change from beat to beat. `hold` (tag `still`) is always offered and is last. `follow` (tags `move`,
`follow`) is offered on floors where the guide asks to be followed.

| event | fields | actions (tags) |
|---|---|---|
{_event_rows()}

`gaze` has `n`, the breaths it lasts; `pick` has `to`, the thing picked up (`jade`, `coin` or `charm`).
Field values: `calls` 1 or 2; `lamps` `lit` or `out`; `breaths` a number; `offer` `tea`; `asked` `where` or
`who`; `onfloor` the thing lying there.

Two floors add a field to every scene: in the incense hall `scene.lamps` is `out` on every third tick of a
scene and `lit` otherwise (an event about the lamps sets its own), and in the scripture library
`scene.breaths` equals `scene.tick`.

### fight

On four of floors 2 to 9 a shade bars the way. Fields: `foe`, `zh`, `foe_hp`, `foe_max`, `atk`, `intent` (what
the foe does this turn), `next` (its next two intents), `turn`, `turns_left`, `last` (your previous action in
this fight, or `null`), `bounty`. Each turn you act first; if the foe still stands it carries out `intent`:

| intent | harm to you |
|---|---|
| `probe` | `round(atk * {D.POWER['probe']})` |
| `relic` | none: it gathers power, and `blast` follows |
| `blast` | `round(atk * {D.POWER['blast']})` |
| `shock` | `round(atk * {D.POWER['shock']})`; `dodge` does not help |
| `falter` | none, and your `strike` does double harm |

| action | tags | effect |
|---|---|---|
| `strike` | `strike`, `noise` | {D.HERO_ATK} harm to the foe, {2 * D.HERO_ATK} while it falters |
| `dodge` | `move` | no harm to you from `probe` or `blast` |
| `guard` | `still` | harm to you halved, rounded down |
| `seal` | `seal` | spends a talisman: {D.SEAL_DMG} harm, and the foe's intent does not happen this turn |
| `flee` | `move`, `turn` | ends the fight for the points in its `fx`: `10 + foe_hp // 8` |

When the foe's health reaches 0 you gain `bounty` points. A shade repeats a fixed round of six or seven
intents with one `falter` in it, and slips away after turn {D.TURN_CAP} with nothing gained. On weak floors its
`atk` is already lowered. House rules apply in fights as anywhere else.

### door

Three gatekeepers `a`, `b`, `c` each make two statements. One keeper always tells the truth (`T`), one always
lies (`F`), and one makes exactly one true statement of the two (`M`). You are not told who is who.

```json
{{"by": "a", "k": "door", "d": "L", "is": true}}
{{"by": "b", "k": "role", "g": "c", "r": "F", "is": false}}
{{"by": "c", "k": "rule", "id": "r9", "void": true}}
```

These read: "door L is the true door" (`is` false: is not); "keeper c is not the liar" (`r` is `T`, `F` or
`M`); "the guide's rule r9 is void" (`void` false: it binds). `view.says` holds the statements shown so far, from
the hall on. All six together leave exactly one true door and settle every guide's rule of the floor. From
floor 4 one keeper, and from floor 7 two, stay silent until you `ask` them in the hall. Actions: `open` with
`to` `L`, `M` or `R` (tag `move`; a wrong door costs {-D.WRONG_DOOR['pts']} points and {-D.WRONG_DOOR['hp']} health and
you go on all the same), or `yield` (tag `follow`; {D.YIELD_DOOR} points, and you go on).

### confront

Top floor only, after its door. If you hold fewer than {D.TELLS_NEEDED} tells the run ends there as a false clear.
Otherwise the scene shows `foe`, `foe_hp`, `atk` and `opening`, and offers `accuse` (tag `speak`), which starts
the last fight, and `leave` (tag `move`), which ends the run as a false clear.

The false guide (墨渊弃徒) has {D.BOSS['hp']} health and
`atk = round({D.BOSS['atk']} * (1 + {D.BOSS['sus_atk']} * suspicion))`.
He falters for the first `opening = min(3, tells - 2)` turns, then repeats:
{', '.join(f'`{i}`' for i in D.BOSS['cycle'])}.
Two gatekeepers are bound to him: `scene.wards` counts those still bound and `scene.freed` those you
unbound. On `detonate` every keeper still bound costs you {D.WARD_BLAST} health (`guard` halves it, `dodge` does not
help) and is lost. `free` (tags `strike`, `noise`) unbinds one keeper; so does `seal` with `to: "ward"`, which
also stops his intent; `seal` with `to: "foe"` works as against a shade. Beating him gives {D.BOSS['win']} points
plus {D.BOSS['rescue']} per keeper you unbound, and ends the run as a true clear. `flee` costs {D.BOSS['flee']} points;
he slips away after turn {D.BOSS_TURNS}; either way the run then ends as a false clear.

## The floors

1 lobby 门厅, 2 ledger gallery 账房回廊, 3 incense hall 香堂, 4 mirror hall 镜廊, 5 tea room 茶室, 6 corridor 长廊,
7 scripture library 经阁, 8 medicine store 药库, 9 shrine 祭堂前厅, 10 top gallery 顶层前廊. Floors 3, 5 and 7 are
weak (`floor.weak`): the guide looks away more and shades hit less hard. Each floor brings a house rule of its
own that stays in force above it, further lines from the plaque, a keeper or the guide, and events that
return on later floors mixed with new ones. Tells are found on floors 1 to 7, nine in all.
"""

GAME = Tower()
