"""The data of the card duel: the shared deck and the twenty hero cards.

The heroes are adapted from the card game of the owner's project feiyue-world ("星穹学园·星律对决",
data under city01/data_city/r23_cards). That game's own rules engine is not part of Trefoil;
these are the same characters and skill ideas restated for the small engine in ``duel.py``,
with numbers tuned there by simulation (docs/arena/DUEL.md has the table). ``source`` names
the card each one was adapted from. Every number a skill uses lives in ``p`` and is printed
into the rules text from there, so the rules and the engine cannot drift apart."""

from __future__ import annotations

from typing import Any

# Card types of the shared deck: (id, display name, copies, what it does).
DECK: tuple[tuple[str, str, int, str], ...] = (
    ("strike", "星刃", 24,
     "Attack one enemy hero in reach for 1 damage. One strike per turn unless something raises the limit."),
    ("dodge", "流光步", 11,
     "Never played on your turn. Spent automatically to cancel a strike aimed at its holder."),
    ("dew", "星露", 6,
     "Heal 1 HP on yourself or your ally (only if wounded). Also spent automatically to survive at 0 HP."),
    ("brew", "燃星饮", 4,
     "Once per turn: your next strike this turn deals +1 damage (spent even if that strike is dodged)."),
    ("duel", "星辉决斗", 4, "Target any enemy hero, distance ignored. See 'Duel'."),
    ("crossbow", "连星弩", 2, "Gear, weapon slot: strike limit +1 on the wearer's turns."),
    ("bow", "苍穹长弓", 2, "Gear, weapon slot: reach +1."),
    ("ward", "棱镜结界", 2, "Gear, armor slot: a strike that would deal more than 1 damage to the wearer deals 1."),
    ("wings", "追星翼", 2, "Gear, mount slot: reach +1."),
    ("veil", "月幕翼", 2, "Gear, mount slot: enemies' distance to the wearer +1."),
)
GEAR_SLOT = {"crossbow": "weapon", "bow": "weapon", "ward": "armor", "wings": "mount", "veil": "mount"}
# What is given up first when the rules discard for you (tolls, burdens): lowest value, then lowest rank.
VALUE = {"wings": 1, "veil": 1, "bow": 1, "crossbow": 1, "ward": 1,
         "brew": 2, "duel": 3, "strike": 4, "dodge": 5, "dew": 6}

START_HAND = 3
DRAW = 2
FIRST_TURN_DRAW = 1  # the hero that opens the match draws one card fewer on its first turn
ROUND_CAP = 12
OFFER = 3

HEROES: dict[str, dict[str, Any]] = {
    "feiyue": {
        "name": "绯月", "hp": 4, "source": "FY_FEIYUE",
        "p": {"gift_draw": 2, "hand_limit": 1},
        "text": "Gift (skill `gift`, your ally's prep, once per round): discard 1 card from 绯月's hand, "
                "the ally draws {gift_draw}. Passive: hand limit +{hand_limit}.",
    },
    "emilie": {
        "name": "艾米莉", "hp": 3, "source": "FY_EMILIE",
        "p": {"evasion": 1, "pilfer_refund": 1, "pilfer_uses": 4},
        "text": "Pilfer (skill `pilfer`, play, once per turn, {pilfer_uses} times per match): take one random hand "
                "card from an enemy hero; that hero then draws {pilfer_refund}. Passive: enemies' distance to her "
                "+{evasion}.",
    },
    "cecilia": {
        "name": "塞西莉娅", "hp": 4, "source": "FY_CECILIA",
        "p": {"second_wind_at": 2, "second_wind": 1},
        "text": "Close in (skill `close`, play, once per turn): choose an enemy hero out of reach; it is in reach "
                "for the rest of the turn. Second wind: at the start of her turn, if her HP is {second_wind_at} "
                "or less, she heals {second_wind}.",
    },
    "bai": {
        "name": "白", "hp": 3, "source": "FY_BAI",
        "p": {"tend_at": 1, "tend": 1, "solace": 1},
        "text": "Tend (automatic, once per round): at the start of her ally's turn, an ally at {tend_at} HP "
                "or less heals {tend}. "
                "Solace (automatic, once per round): when 白 or her ally takes damage, 白 draws {solace}.",
    },
    "fuli": {
        "name": "弗莉", "hp": 3, "source": "FY_FULI",
        "p": {"blaze_cost": 1, "blaze_draw": 2, "blaze_strikes": 1, "spark": 1},
        "text": "Blaze (skill `blaze`, play, once per turn, needs HP 2+): lose {blaze_cost} HP, draw {blaze_draw}, "
                "strike limit +{blaze_strikes} this turn. Spark: when her strike is dodged she draws {spark}.",
    },
    "yunheng": {
        "name": "云衡", "hp": 3, "source": "FY_TAOIST",
        "p": {"deduce_max": 2, "deduce_bonus": 1, "burden": 1},
        "text": "Deduce (skill `deduce`, own prep): discard 1 or {deduce_max} cards, draw as many, plus "
                "{deduce_bonus} more if he discarded {deduce_max}. Burden (skill `burden`, play, once per turn, no "
                "cost): until 云衡's next turn the chosen enemy hero pays {burden} extra card(s) for every strike "
                "it plays.",
    },
    "madeleine": {
        "name": "玛德琳", "hp": 3, "source": "FY_TOWN_BAKER",
        "p": {"pantry_below": 2, "pantry": 1, "bank_draw": 2},
        "text": "Pantry: at the start of her turn, if she holds fewer than {pantry_below} cards she draws {pantry}. "
                "Bank (skill `bank`, own end phase): discard 1 card; at the start of her next turn she draws "
                "{bank_draw}.",
    },
    "caspar": {
        "name": "卡斯帕", "hp": 4, "source": "FY_TOWN_MERCHANT",
        "p": {"tinker": 1},
        "text": "Trade (skill `trade`, play, once per turn): give one chosen hand card to another hero who holds "
                "cards (ally or enemy) and take one of theirs at random. Tinker: he draws {tinker} each time he "
                "equips gear.",
    },
    "yuefei": {
        "name": "橘悦翡", "hp": 3, "source": "FY_YUEFEI",
        "p": {"riposte": 1, "expose_cost": 1, "expose": 1},
        "text": "Riposte (automatic, once per round): when any strike is dodged she draws {riposte}. Expose (skill "
                "`expose`, play, once per turn): discard {expose_cost} card(s); until her next turn the chosen enemy "
                "hero takes +{expose} damage from strikes.",
    },
    "seraphina": {
        "name": "塞拉菲娜", "hp": 4, "source": "FY_SERAPHINA",
        "p": {"aegis": 1, "mend": 1},
        "text": "Aegis (skill `aegis`, your ally's prep, once per round): discard 1 card from 塞拉菲娜's "
                "hand; until that ally's next turn it takes {aegis} less damage from every hit. Mend (skill `mend`, "
                "own prep, only if wounded): discard 1 card, heal {mend}.",
    },
    "yuntang": {
        "name": "云棠", "hp": 3, "source": "FY_TAOIST_SISTER",
        "p": {"toll": 1, "toll_uses": 4, "resolve_at": 1, "resolve": 1},
        "text": "Toll ({toll_uses} times per match): a strike aimed at her costs the attacker {toll} extra card. "
                "Resolve: if her HP is {resolve_at} or less at the start of her turn, her strikes deal +{resolve} "
                "damage that turn.",
    },
    "rosa": {
        "name": "罗莎", "hp": 4, "source": "cards_candidate 罗莎",
        "p": {"echo_step": 1, "echo_uses": 2},
        "text": "Echo step (automatic, {echo_uses} times per match, once between her own turns): when any strike is "
                "dodged she draws {echo_step}. Cycle (skill `cycle`, own prep): discard 1 card, draw 1.",
    },
    "mirei": {
        "name": "米蕾", "hp": 4, "source": "cards_candidate 米蕾",
        "p": {"bank_draw": 2, "bank_uses": 3, "hand_limit": 1},
        "text": "Bank (skill `bank`, own end phase, {bank_uses} times per match): discard 1 card; at the start of "
                "her next turn she draws {bank_draw}. Passive: hand limit +{hand_limit}.",
    },
    "eli": {
        "name": "伊莱", "hp": 4, "source": "cards_candidate 伊莱",
        "p": {"spark": 2, "spark_uses": 3},
        "text": "Mark (skill `mark`, play, once per turn): choose an enemy hero out of reach; it is in reach for the "
                "rest of the turn. Spark ({spark_uses} times per match): when his strike is dodged he draws {spark}.",
    },
    "oren": {
        "name": "奥伦", "hp": 4, "source": "cards_candidate 奥伦",
        "p": {"toll": 1, "toll_uses": 3, "reach": 1},
        "text": "Toll ({toll_uses} times per match): a strike or duel aimed at him costs the attacker {toll} extra "
                "card. Passive: reach +{reach}.",
    },
    "bruno": {
        "name": "布鲁诺", "hp": 4, "source": "cards_candidate 布鲁诺",
        "p": {"tinker": 1, "hand_limit": 1},
        "text": "Tinker: the first gear he equips on each of his turns draws him {tinker}. "
                "Passive: hand limit +{hand_limit}.",
    },
    "yechuan": {
        "name": "叶川遥", "hp": 3, "source": "C001 (display name 叶川遥)",
        "p": {"rush_strikes": 2, "rush_draw": 2, "rest_draw": 4},
        "text": "One stance per turn, chosen in his prep. Rush (skill `rush`): skip the draw phase; strike limit "
                "+{rush_strikes} this turn and he draws {rush_draw} after his first strike resolves. Rest (skill "
                "`rest`): draw as usual but skip the play and discard phases; at the start of his next turn he "
                "draws {rest_draw}.",
    },
    "shenlan": {
        "name": "深蓝岚", "hp": 3, "source": "C010 (display name 深蓝岚)",
        "p": {"swap_max": 2, "contest": 1, "contest_draw": 1},
        "text": "Swap (skill `swap`, own prep): discard 1 or {swap_max} cards, draw as many. Contest (skill "
                "`contest`, play, once per turn): choose one of her hand cards and an enemy hero who holds cards; "
                "that hero's highest-rank card is revealed; both cards are discarded and the lower rank's holder "
                "loses {contest} HP (a tie costs nobody). If the enemy loses, 深蓝岚 draws {contest_draw}.",
    },
    "kanon": {
        "name": "花音弦", "hp": 4, "source": "C026 (display name 花音弦)",
        "p": {"charge_cost": 2, "release_draw": 2, "echo": 1, "echo_max": 2},
        "text": "Charge (skill `charge`, own end phase): discard {charge_cost} cards; her next turn is a release "
                "turn and opens with {release_draw} extra cards. Echo: on a release turn, each time she gains cards "
                "outside the draw phase (the opening extra cards count) the enemy hero with the lowest HP (front "
                "first on a tie) loses {echo} HP, at most {echo_max} times per turn. HP loss ignores shields.",
    },
    "haibara": {
        "name": "灰原奏", "hp": 4, "source": "C063 (display name 灰原奏)",
        "p": {"heavy": 1, "heavy_max": 1, "invert_uses": 1},
        "text": "Heavy: her strikes deal +{heavy} damage per piece of gear she has equipped, at most +{heavy_max}. "
                "Invert (skill `invert`, own prep, {invert_uses} time(s) per match): skip the draw phase; until "
                "her next turn the first damage she would take heals her by that amount instead.",
    },
}


def hero_text(hero_id: str) -> str:
    hero = HEROES[hero_id]
    return hero["text"].format(**hero["p"])
