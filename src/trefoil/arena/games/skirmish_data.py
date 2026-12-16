"""Pets, skills and arenas of the pet skirmish, as plain data.

The ten pets, their elements, skill names and the element chart come from the pet battle of
one of the owner's game projects (its region-one species table); the owner allowed them to be
public.
Numbers were re-tuned for a three-seat grid fight: docs/arena/SKIRMISH.md says what changed
and shows the matchup tables the tuning was checked against."""

from __future__ import annotations

SIZE = 7  # the board is SIZE x SIZE; a cell is [x, y], x to the right, y downwards
ELEMENTS = ("tide", "grove", "ember", "stone", "frost", "volt", "gale", "lune")

# CHART[attack element][target element]; a pair that is not listed is 1.0
CHART: dict[str, dict[str, float]] = {
    "tide": {"ember": 1.3, "stone": 1.3, "grove": 0.77, "tide": 0.85},
    "grove": {"tide": 1.3, "stone": 1.3, "ember": 0.77, "gale": 0.77, "grove": 0.85},
    "ember": {"grove": 1.3, "frost": 1.3, "tide": 0.77, "stone": 0.77, "ember": 0.85},
    "stone": {"ember": 1.3, "volt": 1.3, "gale": 1.3, "grove": 0.77, "stone": 0.85},
    "frost": {"grove": 1.3, "gale": 1.3, "ember": 0.77, "tide": 0.77, "frost": 0.85},
    "volt": {"tide": 1.3, "gale": 1.3, "stone": 0.77, "grove": 0.77, "volt": 0.85},
    "gale": {"grove": 1.3, "volt": 0.77, "stone": 0.77, "gale": 0.85},
    "lune": {"lune": 0.85},
}

DAMAGE_SCALE = 0.27
STAGE_STEP = 0.25  # each stage of atk, def or spd is 25 %
STAGE_CAP = 2
STAGE_TURNS = 3  # own activations a stage change lasts after the last change
STATUS_TURNS = {"soaked": 2, "chill": 2, "root": 1, "mark": 2}
CHILL_SPEED = 0.7
SOAKED_VOLT = 1.3
MARK_HIT = 1.25
FIELD_TAKEN = 0.75
COVER_TAKEN = 0.8
FLANK = 1.2
LINK_TAKEN = 0.9
GUARD_TAKEN = 0.5
BRACE_TAKEN = 0.7
THORNS = 0.3
SLAM = 0.08  # of max health, when a push is blocked
BOUNTY_HEAL = 0.20
BOUNTY_ENERGY = 2
ENERGY_START = 2
ENERGY_CAP = 8
GAUGE = 1000
RING_AT = (36, 60)  # activation counts at which the outer ring, then the next ring, turns deadly
RING_LOSS = 0.15  # of max health, at the start of an activation inside the ring
SURVIVOR_POINTS = 0.5  # added to the last seat standing
RUNNER_UP_POINTS = 0.2  # added to the seat eliminated last
CLOCK_CAP = 120  # activations; the match then stops and the seats still standing share the bonuses
ABSENT = 2  # pets the seed leaves out of the draft pool, so that the same bots meet in more than 24 set-ups

# kind: hit | heal | buff | guard | hex.  reach is Chebyshev distance; 0 means the pet itself.
SKILLS: dict[str, dict] = {
    # ink_turtle
    "tail_slap": {"name": "尾浪拍", "kind": "hit", "el": "tide", "pow": 40, "reach": 1, "cost": 0, "status": "soaked"},
    "ink_tide": {"name": "砚墨潮书", "kind": "hit", "el": "tide", "pow": 60, "reach": 3, "cost": 2, "status": "soaked"},
    "quake_stomp": {"name": "震地践踏", "kind": "hit", "el": "stone", "pow": 70, "reach": 1, "cost": 3, "splash": 0.5},
    "shell_ward": {"name": "砚甲", "kind": "guard", "el": "stone", "reach": 0, "cost": 1, "self_stage": ("def", 1)},
    "rock_slide": {"name": "落石", "kind": "hit", "el": "stone", "pow": 56, "reach": 4, "cost": 2},
    # spark_ferret
    "spark_bite": {"name": "电牙", "kind": "hit", "el": "volt", "pow": 38, "reach": 1, "cost": 0},
    "spark_rush": {"name": "闪电奔袭", "kind": "hit", "el": "volt", "pow": 50, "reach": 2, "cost": 1},
    "storm_bolt": {"name": "落雷", "kind": "hit", "el": "volt", "pow": 74, "reach": 4, "cost": 3},
    "static_charge": {"name": "静电蓄势", "kind": "buff", "el": "volt", "reach": 0, "cost": 1, "self_stage": ("atk", 1)},
    "thunder_fang": {"name": "雷牙", "kind": "hit", "el": "volt", "pow": 60, "reach": 1, "cost": 2, "status": "root"},
    # zheng
    "ember_claw": {"name": "焰爪", "kind": "hit", "el": "ember", "pow": 44, "reach": 1, "cost": 0},
    "flame_dash": {"name": "炎突", "kind": "hit", "el": "ember", "pow": 54, "reach": 2, "cost": 1},
    "five_tails": {"name": "五尾焰鸣", "kind": "hit", "el": "ember", "pow": 70, "reach": 2, "cost": 3, "splash": 0.5},
    "boulder_toss": {"name": "落石", "kind": "hit", "el": "stone", "pow": 56, "reach": 3, "cost": 2},
    "guard_up": {"name": "守势", "kind": "guard", "el": "", "reach": 0, "cost": 1},
    # moss_lynx
    "leaf_dart": {"name": "叶镖", "kind": "hit", "el": "grove", "pow": 36, "reach": 2, "cost": 0},
    "vine_bind": {"name": "藤缚", "kind": "hit", "el": "grove", "pow": 24, "reach": 2, "cost": 1, "status": "root"},
    "forest_pounce": {
        "name": "林影突袭", "kind": "hit", "el": "grove", "pow": 54, "reach": 2, "cost": 2, "vs": ("root", 1.3),
    },
    "ancient_root": {"name": "古根缠击", "kind": "hit", "el": "grove", "pow": 72, "reach": 3, "cost": 3},
    "ambush_cry": {"name": "潜伏一声", "kind": "hit", "el": "grove", "pow": 46, "reach": 2, "cost": 2, "haste": 400},
    # frost_hare
    "frost_nibble": {"name": "霜绒轻咬", "kind": "hit", "el": "frost", "pow": 34, "reach": 1, "cost": 0, "status": "chill"},
    "quick_hop": {"name": "疾速蹦跳", "kind": "buff", "el": "", "reach": 0, "cost": 1, "self_stage": ("spd", 1)},
    "ice_shard": {"name": "冰棱", "kind": "hit", "el": "frost", "pow": 58, "reach": 3, "cost": 2},
    "snowball_roll": {
        "name": "雪球滚滚", "kind": "hit", "el": "frost", "pow": 60, "reach": 2, "cost": 2, "push": 1, "splash": 0.5,
    },
    "air_slash": {"name": "风刃", "kind": "hit", "el": "gale", "pow": 58, "reach": 3, "cost": 2},
    # luan
    "ember_feather": {"name": "焰羽", "kind": "hit", "el": "ember", "pow": 40, "reach": 2, "cost": 0},
    "spear_dive": {"name": "鹭枪俯冲", "kind": "hit", "el": "gale", "pow": 56, "reach": 2, "cost": 1},
    "wind_focus": {"name": "凝风姿态", "kind": "buff", "el": "gale", "reach": 0, "cost": 1, "self_stage": ("spd", 1)},
    "five_colors": {"name": "五彩鸾鸣", "kind": "hit", "el": "ember", "pow": 64, "reach": 3, "cost": 2},
    "tempest": {"name": "暴风", "kind": "hit", "el": "gale", "pow": 70, "reach": 4, "cost": 3, "push": 1},
    # komainu
    "crystal_shard": {"name": "晶刺", "kind": "hit", "el": "stone", "pow": 38, "reach": 2, "cost": 0},
    "spine_guard": {"name": "晶刺防御", "kind": "guard", "el": "stone", "reach": 0, "cost": 1, "thorns": True},
    "stone_press": {
        "name": "岩壳重压", "kind": "hit", "el": "stone", "pow": 50, "reach": 1, "cost": 1, "stage": ("def", -1),
    },
    "a_un": {"name": "阿吽一喝", "kind": "hit", "el": "stone", "pow": 62, "reach": 3, "cost": 2, "push": 1},
    "full_moon": {"name": "满月之辉", "kind": "hit", "el": "lune", "pow": 72, "reach": 4, "cost": 3, "status": "mark"},
    # baize
    "moon_dust": {"name": "月尘", "kind": "hit", "el": "lune", "pow": 34, "reach": 2, "cost": 0, "status": "mark"},
    "willow_song": {"name": "柳歌", "kind": "heal", "el": "grove", "reach": 2, "cost": 2, "amount": 0.25},
    "true_name": {"name": "直呼其名", "kind": "hex", "el": "lune", "reach": 3, "cost": 1, "stage": ("atk", -1)},
    "moonbeam": {"name": "月光束", "kind": "hit", "el": "lune", "pow": 60, "reach": 4, "cost": 2},
    "bramble_lash": {"name": "荆鞭", "kind": "hit", "el": "grove", "pow": 54, "reach": 2, "cost": 2, "status": "root"},
    # fuzhu
    "splash_jet": {"name": "水箭", "kind": "hit", "el": "tide", "pow": 42, "reach": 3, "cost": 0},
    "rain_veil": {"name": "雨帘", "kind": "hex", "el": "tide", "reach": 3, "cost": 1, "status": "soaked", "area": True},
    "flood": {
        "name": "四角引潮", "kind": "hit", "el": "tide", "pow": 66, "reach": 3, "cost": 3, "splash": 0.5,
        "status": "soaked",
    },
    "water_mend": {"name": "清泉疗愈", "kind": "heal", "el": "tide", "reach": 1, "cost": 1, "amount": 0.16},
    "gale_blade": {"name": "风刃", "kind": "hit", "el": "gale", "pow": 58, "reach": 3, "cost": 2},
    # huiji
    "frost_fang": {"name": "霜牙", "kind": "hit", "el": "frost", "pow": 44, "reach": 1, "cost": 0, "status": "chill"},
    "snow_veil": {
        "name": "雪幕", "kind": "hex", "el": "frost", "reach": 2, "cost": 1, "status": "chill", "stage": ("spd", -1),
    },
    "moon_patrol": {
        "name": "月下巡林", "kind": "hit", "el": "lune", "pow": 60, "reach": 2, "cost": 2, "vs": ("chill", 1.5),
    },
    "tide_lance": {"name": "激流枪", "kind": "hit", "el": "tide", "pow": 60, "reach": 3, "cost": 2},
    "hail_storm": {
        "name": "冰雹", "kind": "hit", "el": "frost", "pow": 66, "reach": 4, "cost": 3, "splash": 0.3, "status": "chill",
    },
}

# trait keys: boost {element: mult} on own skills, resist {element: mult} on damage taken,
# anchor (cannot be pushed), fly (terrain and other pets do not slow or block its path),
# head_start (gauge at the start), low_hp_spd (speed mult below a third of max health),
# aura (an adjacent ally takes this mult), regen (share of max health at each own activation)
PETS: dict[str, dict] = {
    "ink_turtle": {
        "name": "砚龟", "types": ("tide", "stone"), "hp": 191, "atk": 49, "def": 80, "spd": 34, "mv": 2,
        "role": "fortress", "trait_name": "厚砚古壳", "trait": {"resist": {"stone": 0.8}, "anchor": True},
        "basic": "tail_slap", "skills": ("ink_tide", "quake_stomp", "shell_ward", "rock_slide"),
    },
    "spark_ferret": {
        "name": "闪电鼬", "types": ("volt",), "hp": 128, "atk": 65, "def": 44, "spd": 81, "mv": 3,
        "role": "striker", "trait_name": "蓄电绒毛", "trait": {"boost": {"volt": 1.2}},
        "basic": "spark_bite", "skills": ("spark_rush", "storm_bolt", "static_charge", "thunder_fang"),
    },
    "zheng": {
        "name": "狰", "types": ("ember", "stone"), "hp": 111, "atk": 65, "def": 52, "spd": 68, "mv": 2,
        "role": "bruiser", "trait_name": "五尾焰", "trait": {"boost": {"ember": 1.2}},
        "basic": "ember_claw", "skills": ("flame_dash", "five_tails", "boulder_toss", "guard_up"),
    },
    "moss_lynx": {
        "name": "苔纹猞", "types": ("grove",), "hp": 121, "atk": 61, "def": 52, "spd": 67, "mv": 3,
        "role": "hunter", "trait_name": "林影猎手", "trait": {"boost": {"grove": 1.2}},
        "basic": "leaf_dart", "skills": ("vine_bind", "forest_pounce", "ancient_root", "ambush_cry"),
    },
    "frost_hare": {
        "name": "霜绒兔", "types": ("frost",), "hp": 146, "atk": 56, "def": 46, "spd": 75, "mv": 3,
        "role": "harrier", "trait_name": "惊跳本能", "trait": {"low_hp_spd": 1.2},
        "basic": "frost_nibble", "skills": ("quick_hop", "ice_shard", "snowball_roll", "air_slash"),
    },
    "luan": {
        "name": "鸾鸟", "types": ("gale", "ember"), "hp": 140, "atk": 71, "def": 44, "spd": 78, "mv": 3,
        "role": "flier", "trait_name": "五彩先鸣", "trait": {"fly": True, "head_start": 400},
        "basic": "ember_feather", "skills": ("spear_dive", "wind_focus", "five_colors", "tempest"),
    },
    "komainu": {
        "name": "狛犬", "types": ("stone", "lune"), "hp": 151, "atk": 55, "def": 74, "spd": 40, "mv": 2,
        "role": "guardian", "trait_name": "守门石狮", "trait": {"resist": {"stone": 0.8}, "aura": 0.85},
        "basic": "crystal_shard", "skills": ("spine_guard", "stone_press", "a_un", "full_moon"),
    },
    "baize": {
        "name": "白泽", "types": ("lune", "grove"), "hp": 107, "atk": 45, "def": 64, "spd": 60, "mv": 2,
        "role": "sage", "trait_name": "通晓万物", "trait": {"resist": {"lune": 0.8}, "regen": 0.03},
        "basic": "moon_dust", "skills": ("willow_song", "true_name", "moonbeam", "bramble_lash"),
    },
    "fuzhu": {
        "name": "夫诸", "types": ("tide", "gale"), "hp": 112, "atk": 55, "def": 50, "spd": 72, "mv": 3,
        "role": "tide caller", "trait_name": "引水", "trait": {"boost": {"tide": 1.15}},
        "basic": "splash_jet", "skills": ("rain_veil", "flood", "water_mend", "gale_blade"),
    },
    "huiji": {
        "name": "灰霁", "types": ("frost", "lune"), "hp": 108, "atk": 54, "def": 62, "spd": 58, "mv": 2,
        "role": "warden", "trait_name": "月下守望", "trait": {"resist": {"lune": 0.8}},
        "basic": "frost_fang", "skills": ("snow_veil", "moon_patrol", "tide_lance", "hail_storm"),
    },
}

# Start anchors; a seat places its pets on free cells at Chebyshev distance <= 1 from its anchor.
ANCHORS = ((1, 1), (5, 1), (3, 5))

# Rows top to bottom. "." open, "#" block (no entry), "c" cover, "h" high ground, "w" shallows.
ARENAS: dict[str, dict] = {
    "meadow": {
        "name": "草坪", "field": ("grove", "gale"),
        "rows": (
            ".......",
            "...c...",
            ".c...c.",
            "...h...",
            "..c.c..",
            ".......",
            ".......",
        ),
    },
    "shallows": {
        "name": "水", "field": ("tide",),
        "rows": (
            ".......",
            "...w...",
            "..www..",
            ".wwhww.",
            "..w.w..",
            ".h...h.",
            ".......",
        ),
    },
    "grove": {
        "name": "树林", "field": ("grove", "lune"),
        "rows": (
            "...#...",
            "..c.c..",
            ".c.c.c.",
            "#..c..#",
            ".c...c.",
            "..c.c..",
            ".......",
        ),
    },
    "court": {
        "name": "石庭", "field": (),
        "rows": (
            ".......",
            "...h...",
            "..#.#..",
            ".h...h.",
            "..#.#..",
            ".......",
            ".......",
        ),
    },
}
