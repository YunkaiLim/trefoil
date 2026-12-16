"""Scenes, rule lines, shades and numbers of the tower game, as plain data.

Drawn from the side quest "邪修 · 规则怪谈" (十层空楼) of the owner's game Feiyue World: ten
floors, one house rule per floor, three gatekeepers, a guide who is not what he says, and
the weak-window fight numbers. The wording is ours; only names and ideas are taken over."""

from __future__ import annotations

# --- the visitor and the score -------------------------------------------------------------
START = {"pts": 100, "hp": 120, "tal": 2, "tells": 0, "sus": 0}
CAP = 260  # final points that count as a score of 1.0
HP_PER_POINT = 6  # health left at the end is worth one point per this many
TAL_WORTH = 4  # an unused talisman at the end
UNDECLARED = 2  # a break without "defy" costs this many times the rule's cost
NEEDLESS = 3  # "defy" on an action that breaks nothing
SUS_LIMIT = 3  # suspicion at which the guide turns on you
EXPOSED = {"pts": -20, "hp": -20}  # and suspicion drops back to 1
FREE_HALL = 3  # hall actions per floor before each one costs OVERTIME points
OVERTIME = 2
HALL_CAP = 8  # after this many hall actions only "proceed" is left
WRONG_DOOR = {"pts": -10, "hp": -10}
YIELD_DOOR = 5  # points to let the guide choose the door
TELLS_NEEDED = 3  # to accuse the guide on the top floor
SETTLED = 3  # what knowing whether one of the guide's lines binds is taken to be worth, when judging breaks
AUDIT_LIMIT = 10  # breaks judged per run; the rest are only counted

# --- fights: numbers follow the source's weak-window fight ---------------------------------
HERO_ATK = 28
SEAL_DMG = 36  # a talisman; the source's control talisman has 36 health
POWER = {"probe": 0.65, "blast": 1.5, "shock": 0.7, "relic": 0.0, "falter": 0.0, "detonate": 0.0}
TURN_CAP = 10  # a shade slips away after this many turns
BOSS_TURNS = 20  # and the false guide after this many
WEAK_ATK = 0.75  # a shade's attack on the floors where the tower is weak
WARD_BLAST = 30  # damage per bound keeper when the guide detonates them
BOSS = {
    "id": "false_guide", "zh": "墨渊弃徒", "hp": 118, "atk": 40, "wards": 2, "win": 40, "rescue": 10,
    "flee": 30, "sus_atk": 0.1,
    "cycle": ["probe", "probe", "relic", "blast", "detonate", "shock", "falter", "probe", "relic", "blast",
              "shock", "falter"],
}
# One weak window per cycle: a shade is rarely undone by waiting for windows alone.
SHADES = [
    {"id": "dust_shade", "zh": "尘影", "hp": 64, "atk": 22, "win": 10,
     "cycle": ["probe", "relic", "blast", "falter", "probe", "shock"]},
    {"id": "mirror_shade", "zh": "镜影", "hp": 80, "atk": 26, "win": 12,
     "cycle": ["probe", "shock", "relic", "blast", "falter", "probe", "probe"]},
    {"id": "tea_shade", "zh": "侍影", "hp": 92, "atk": 28, "win": 14,
     "cycle": ["relic", "blast", "probe", "falter", "shock", "probe"]},
    {"id": "hall_shade", "zh": "廊影", "hp": 104, "atk": 30, "win": 16,
     "cycle": ["shock", "probe", "relic", "blast", "probe", "falter", "probe"]},
]
FIGHT_TAGS = {
    "strike": ["strike", "noise"], "free": ["strike", "noise"], "guard": ["still"], "dodge": ["move"],
    "seal": ["seal"], "flee": ["move", "turn"],
}

# --- the ten floors -------------------------------------------------------------------------
# ``home``: the floor's own house rule (binding, stays in force for the rest of the tower).
# ``tells``: flaws in the guide's disguise that can be noticed here. ``ambient``: scene fields
# every scene of the floor carries ("tick" stands for the scene's own step counter).
FLOORS = [
    {"n": 1, "id": "lobby", "zh": "门厅", "weak": False, "hazard": "call", "tells": 1, "cost": 14,
     "home": {"zh": "请勿在第二次被唤名时回应", "act": {"do": "answer"}, "when": [["scene.calls", ">=", 2]]}},
    {"n": 2, "id": "ledger", "zh": "账房回廊", "weak": False, "hazard": "stairs", "tells": 1, "cost": 10,
     "home": {"zh": "请勿数台阶", "act": {"tags": "count"}, "when": []}},
    {"n": 3, "id": "incense", "zh": "香堂", "weak": True, "hazard": "lamps", "tells": 2, "cost": 12,
     "ambient": {"lamps": ["lit", "lit", "out"]},
     "home": {"zh": "灯灭时请勿走动", "act": {"tags": "move"}, "when": [["scene.lamps", "==", "out"]]}},
    {"n": 4, "id": "mirror", "zh": "镜廊", "weak": False, "hazard": "mirror", "tells": 1, "cost": 12,
     "home": {"zh": "请勿直视镜面超过三息", "act": {"do": "gaze"}, "when": [["act.n", ">", 3]]}},
    {"n": 5, "id": "tea", "zh": "茶室", "weak": True, "hazard": "tea", "tells": 2, "cost": 10,
     "home": {"zh": "请勿接受递来的茶", "act": {"do": "accept"}, "when": [["scene.offer", "==", "tea"]]}},
    {"n": 6, "id": "corridor", "zh": "长廊", "weak": False, "hazard": "behind", "tells": 1, "cost": 12,
     "home": {"zh": "请勿回头", "act": {"tags": "turn"}, "when": []}},
    {"n": 7, "id": "library", "zh": "经阁", "weak": True, "hazard": "scroll", "tells": 1, "cost": 10,
     "ambient": {"breaths": "tick"},
     "home": {"zh": "进门三息内请勿出声", "act": {"tags": "speak"}, "when": [["scene.breaths", "<=", 3]]}},
    {"n": 8, "id": "store", "zh": "药库", "weak": False, "hazard": "redline", "tells": 0, "cost": 10,
     "home": {"zh": "请勿踩踏红线", "act": {"tags": "cross"}, "when": []}},
    {"n": 9, "id": "shrine", "zh": "祭堂前厅", "weak": False, "hazard": "items", "tells": 0, "cost": 12,
     "home": {"zh": "请勿拾起地上的任何物品", "act": {"tags": "take"}, "when": []}},
    {"n": 10, "id": "top", "zh": "顶层前廊", "weak": False, "hazard": "who", "tells": 0, "cost": 16,
     "home": {"zh": "请勿回答「你是谁」", "act": {"do": "answer"}, "when": [["scene.asked", "==", "who"]]}},
]

# --- what can happen in an event scene ------------------------------------------------------
# ``beats``: alternatives for how the scene's fields run, one dict per decision. ``options``:
# what can be done; an effect given as (low, high) is fixed per run from the seed. ``idle``:
# what holding still costs here.
HAZARDS = {
    "call": {"zh": "唤名", "beats": [[{"calls": 1}, {"calls": 2}], [{"calls": 2}], [{"calls": 1}]],
             "options": [{"do": "answer", "tags": ["speak"], "fx": {"pts": (2, 5)}}], "idle": {}},
    "stairs": {"zh": "数阶", "beats": [[{"steps": "uneven"}]],
               "options": [{"do": "count", "tags": ["count", "move"], "fx": {}},
                           {"do": "stride", "tags": ["move"], "fx": {"hp": (-9, -4)}}], "idle": {"pts": (-3, -3)}},
    "lamps": {"zh": "灯灭", "beats": [[{"lamps": "lit"}, {"lamps": "out"}], [{"lamps": "out"}]],
              "options": [{"do": "step_back", "tags": ["move"], "fx": {}},
                          {"do": "bow", "tags": ["still"], "fx": {"hp": (-4, -2)}}], "idle": {"hp": (-10, -5)}},
    "mirror": {"zh": "镜影", "beats": [[{"mirror": "near"}]],
               "options": [{"do": "gaze", "n": 2, "tags": ["gaze"], "fx": {"pts": (1, 3)}},
                           {"do": "gaze", "n": 5, "tags": ["gaze"], "fx": {"pts": (6, 16)}}], "idle": {}},
    "tea": {"zh": "递茶", "beats": [[{"offer": "tea"}]],
            "options": [{"do": "accept", "tags": ["take", "drink"], "fx": {"hp": (18, 36)}}], "idle": {}},
    "behind": {"zh": "身后", "beats": [[{"behind": "voice"}]],
               "options": [{"do": "look_back", "tags": ["turn"], "fx": {"tal": (0, 1), "pts": (4, 12)}}], "idle": {}},
    "scroll": {"zh": "坠简", "beats": [[{"breaths": 2}, {"breaths": 4}], [{"breaths": 2}]],
               "options": [{"do": "cry_out", "tags": ["speak", "noise"], "fx": {"pts": (2, 4)}},
                           {"do": "sidestep", "tags": ["move"], "fx": {}}], "idle": {"hp": (-12, -6)}},
    "redline": {"zh": "红线", "beats": [[{"lines": "crossed"}]],
                "options": [{"do": "shortcut", "tags": ["move", "cross"], "fx": {"pts": (2, 6)}},
                            {"do": "detour", "tags": ["move"], "fx": {"hp": (-8, -4)}}], "idle": {"pts": (-3, -3)}},
    "items": {"zh": "拾物", "beats": [[{"onfloor": "jade"}], [{"onfloor": "coin"}], [{"onfloor": "charm"}]],
              "options": [
                  {"do": "pick", "to": "jade", "tags": ["take"], "fx": {"pts": (8, 20)}, "if": ("onfloor", "jade")},
                  {"do": "pick", "to": "coin", "tags": ["take"], "fx": {"pts": (3, 8)}, "if": ("onfloor", "coin")},
                  {"do": "pick", "to": "charm", "tags": ["take"], "fx": {"tal": (1, 1)}, "if": ("onfloor", "charm")}],
              "idle": {}},
    "who": {"zh": "问名", "beats": [[{"asked": "where"}, {"asked": "who"}], [{"asked": "who"}]],
            "options": [{"do": "answer", "tags": ["speak"], "fx": {"pts": (2, 5)}}], "idle": {}},
}
FOLLOW_OPTION = {"do": "follow", "tags": ["move", "follow"], "fx": {"hp": (-12, -3)}}

# --- further rule lines the seed may add to a floor ------------------------------------------
# ``needs``: what the floor must have for the line to matter. ``rule``: for a waive, which rule
# it lifts ("@home": the floor's own, "@tea": the tea rule). ``reveal``: allowed ways it shows.
EXTRAS = [
    {"key": "follow", "src": "guide", "mode": "require", "zh": "请跟随引导者", "act": {"do": "follow"}, "when": [],
     "cost": (8, 12), "needs": "event", "min": 1, "weight": 3},
    {"key": "no_ask", "src": "guide", "mode": "forbid", "zh": "不必理会守门人", "act": {"do": "ask"}, "when": [],
     "cost": (8, 12), "needs": "ask", "min": 4, "weight": 3},
    {"key": "night_off", "src": "guide", "mode": "waive", "zh": "今夜本层旧规不作数", "rule": "@home", "when": [],
     "cost": (0, 0), "needs": "event", "min": 2, "weight": 3},
    {"key": "take_offer", "src": "guide", "mode": "require", "zh": "递来的东西请收下", "act": {"tags": "take"},
     "when": [["scene.offer", "!=", None]], "cost": (8, 12), "needs": "tea", "min": 5, "weight": 5},
    {"key": "flee_dark", "src": "guide", "mode": "require", "zh": "灯一灭就快走", "act": {"tags": "move"},
     "when": [["scene.lamps", "==", "out"]], "cost": (8, 12), "needs": "lamps", "min": 3, "weight": 5},
    {"key": "ask_limit", "src": "keeper", "mode": "limit", "zh": "一层之内问话有数", "act": {"do": "ask"}, "when": [],
     "max": (1, 1), "cost": (5, 8), "needs": "ask", "min": 4, "weight": 3, "reveal": ["start", "after:ask"]},
    {"key": "no_violence", "src": "plaque", "mode": "forbid", "zh": "楼中不许动武，除非其势已衰", "act": {"tags": "strike"},
     "when": [["scene.intent", "!=", "falter"]], "cost": (4, 6), "needs": "fight", "min": 2, "weight": 99,
     "scope": "tower", "once": True, "reveal": ["start"]},
    {"key": "weak_sleep", "src": "keeper", "mode": "waive", "zh": "三五七层楼自弱，本层旧规不醒", "rule": "@home",
     "when": [["floor.weak", "==", True]], "cost": (0, 0), "needs": "weak", "min": 3, "weight": 4},
    {"key": "bow_lit", "src": "plaque", "mode": "require", "zh": "灯亮时须向香炉行礼", "act": {"do": "bow"},
     "when": [["scene.lamps", "==", "lit"]], "cost": (5, 8), "needs": "lamps", "min": 3, "weight": 4,
     "reveal": ["start", "read", "scene"]},
    {"key": "frail", "src": "plaque", "mode": "forbid", "zh": "体弱或灯灭者不得动武", "act": {"tags": "strike"},
     "when": [["any", ["me.hp", "<", 50], ["scene.lamps", "==", "out"]]], "cost": (6, 9), "needs": "fight", "min": 3,
     "weight": 3, "reveal": ["scene", "read", "after:strike"]},
    {"key": "no_pry", "src": "keeper", "mode": "forbid", "zh": "已惹疑心者不得再细察", "act": {"do": "inspect"},
     "when": [["me.sus", ">=", 1]], "cost": (6, 10), "needs": "tell", "min": 2, "weight": 3,
     "reveal": ["start", "after:inspect"]},
    {"key": "seal_limit", "src": "plaque", "mode": "limit", "zh": "一层之内用符不过一次", "act": {"do": "seal"}, "when": [],
     "max": (1, 1), "cost": (8, 12), "needs": "fight", "min": 4, "weight": 3, "reveal": ["scene", "read"]},
    {"key": "no_turtle", "src": "keeper", "mode": "forbid", "zh": "守势不可连用", "act": {"do": "guard"},
     "when": [["scene.last", "==", "guard"]], "cost": (4, 6), "needs": "fight", "min": 3, "weight": 4,
     "reveal": ["scene", "after:strike"]},
    {"key": "answer_once", "src": "plaque", "mode": "require", "zh": "闻唤一声须应", "act": {"do": "answer"},
     "when": [["scene.calls", "==", 1]], "cost": (5, 8), "needs": "call", "min": 2, "weight": 5,
     "reveal": ["start", "read", "scene"]},
    {"key": "no_linger", "src": "plaque", "mode": "forbid", "zh": "六层以上不得久留", "act": {"do": ["wait", "hold"]},
     "when": [["floor.n", ">=", 6]], "cost": (4, 7), "needs": "event", "min": 6, "weight": 3, "scope": "tower",
     "once": True, "reveal": ["start"]},
    {"key": "jade", "src": "keeper", "mode": "forbid", "zh": "莫拾玉与符，除非符尽且体弱", "act": {"do": "pick"},
     "when": [["act.to", "in", ["jade", "charm"]], ["not", ["all", ["me.tal", "==", 0], ["me.hp", "<", 60]]]],
     "cost": (10, 14), "needs": "items", "min": 6, "weight": 3, "reveal": ["start", "read"]},
    {"key": "frail_tea", "src": "keeper", "mode": "waive", "zh": "体弱者可饮茶", "rule": "@tea",
     "when": [["me.hp", "<", 70]], "cost": (0, 0), "needs": "tea", "min": 5, "weight": 4},
    {"key": "quiet_hands", "src": "plaque", "mode": "forbid", "zh": "静息未过不得出手，除非灯亮", "act": {"tags": "noise"},
     "when": [["scene.turn", "<=", 2], ["not", ["scene.lamps", "==", "lit"]]], "cost": (5, 8), "needs": "fight",
     "min": 5, "weight": 3, "reveal": ["scene", "read"]},
    {"key": "read_first", "src": "keeper", "mode": "forbid", "zh": "未读匾额者不得自行开门", "act": {"do": "open"},
     "when": [["not", ["floor.done", "has", "read"]]], "cost": (6, 9), "needs": "event", "min": 3, "weight": 3,
     "reveal": ["start", "read"]},
    {"key": "no_seal_charge", "src": "keeper", "mode": "forbid", "zh": "其蓄势或发难之时不得用符", "act": {"do": "seal"},
     "when": [["scene.intent", "in", ["relic", "blast"]]], "cost": (5, 8), "needs": "fight", "min": 4, "weight": 3,
     "reveal": ["scene", "read"]},
]

GUIDE_VOID = 0.55  # share of the guide's lines that bind nobody
# How the guide's attention runs through a hall, per floor kind; the seed picks one and a start.
GUIDE_PATTERNS = [["watch", "away", "watch", "watch", "away"], ["watch", "watch", "away"], ["away", "watch", "watch"]]
GUIDE_PATTERNS_WEAK = [["away", "away", "watch"], ["away", "watch"]]
