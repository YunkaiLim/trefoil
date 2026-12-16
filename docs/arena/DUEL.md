# Card duel (`duel`)

A two-seat card game for the arena: hidden hands, twenty hero cards with interacting skills, a
shared deck, and matches short enough to play by the thousand.

**What this is and is not.** The twenty heroes are adapted from the card game in the owner's
feiyue-world project (`city01/data_city/r23_cards`, "星穹学园·星律对决"). That game's own rules
engine is not part of Trefoil. `duel` is a new, small engine written for the arena; the heroes
keep their names and the idea of each skill, and their numbers were re-tuned here by simulation.
A result in this game says nothing about how a card performs in the original game.

Code: `src/trefoil/arena/games/duel.py` (engine, greedy baseline, probes, rules text) and
`src/trefoil/arena/games/duel_cards.py` (deck and heroes as data). The complete rules a bot
author receives come from `GAME.rules()` and are built from that data, so the text and the engine
cannot drift apart.

## The game in short

- Each seat is dealt 3 of the 20 heroes by the seed and picks 2, one for the front row and one
  for the back row, without seeing the other seat's offer or pick.
- Each hero has its own hand, HP (3 or 4) and three gear slots. Heroes act in the order seat 0
  front, seat 1 front, seat 0 back, seat 1 back. A turn is prep, draw 2, play, end, discard down
  to the hand limit (current HP plus bonuses).
- Shared deck of 59 cards in 10 types: 星刃 strike x24, 流光步 dodge x11, 星露 dew x6, 燃星饮 brew x4,
  星辉决斗 duel x4, and two each of 连星弩 crossbow, 苍穹长弓 bow, 棱镜结界 ward, 追星翼 wings, 月幕翼 veil.
- Reach and distance stand in for seating distance: a front hero is at distance 1, a covered back
  hero at 2; gear and skills move both numbers.
- Responses that leave little to decide are automatic: a dodge is always spent, a dew rescues a
  hero at 0 HP, a duel burns the lowest-rank strikes, extra costs take the cheapest cards.
- A seat wins when both enemy heroes have fallen. After round 12 the match is decided on standing
  (total HP, then living heroes, then hand cards, else a draw).
- One decision per call. The last legal action is always the safe default (pass, end the turn,
  discard the last card, or the last pick), which is what the referee plays for a bot that fails.

What it asks of a bot: read a hidden-information position from a compact view (largest seen:
3.8 KB), spend scarce cards across two heroes, time skills with costs and per-match limits, choose
targets under reach, and pick and place two heroes out of three.

## The twenty cards

HP and skill numbers below are the ones in this engine. "Changed" lists every difference from the
source card apart from wording.

| id | Card | Source | Skills here | Changed in the adaptation | Why it is in the set |
| --- | --- | --- | --- | --- | --- |
| `feiyue` | 绯月 | FY_FEIYUE | Gift: once per round at the ally's turn start, discard 1, the ally draws 2. Hand limit +1. | Nothing. | A support skill that acts on the other hero's turn and costs a card. |
| `emilie` | 艾米莉 | FY_EMILIE | Pilfer: take a random enemy hand card, that hero draws 1. Enemies' distance to her +1. | Pilfer limited to 4 uses per match. | Hand disruption plus a positional passive. |
| `cecilia` | 塞西莉娅 | FY_CECILIA | Close in: an enemy out of reach is in reach this turn. Second wind: heal 1 at turn start at 2 HP or less. | Second wind fires at 2 HP or less (source: exactly 1). | Reach play and a comeback rule. |
| `bai` | 白 | FY_BAI | Tend: once per round an ally at 1 HP heals 1 at its turn start. Solace: once per round draw 1 when she or her ally is damaged. | Tend only at 1 HP (source: any wounded ally) and automatic. | Healing and card flow that both depend on the ally. |
| `fuli` | 弗莉 | FY_FULI | Blaze: lose 1 HP, draw 2, one more strike this turn. Spark: draw 1 when her strike is dodged. | Blaze draws 2 (source: 3). | HP as a resource. |
| `yunheng` | 云衡 | FY_TAOIST | Deduce: discard 1 or 2 in prep, draw as many, plus 1 for two. Burden: an enemy pays 1 extra card per strike until his next turn. | HP 3 (source 4); Burden is free (source: discard 1); Deduce gives 1 extra card for two. | Hand filtering plus a tax on the opponent. |
| `madeleine` | 玛德琳 | FY_TOWN_BAKER | Pantry: draw 1 at turn start with fewer than 2 cards. Bank: discard 1 at end, draw 2 next turn. | HP 3 (source 4). | Delayed card advantage. |
| `caspar` | 卡斯帕 | FY_TOWN_MERCHANT | Trade: give a chosen card, take a random one. Tinker: draw 1 for every gear equipped. | Trade no longer draws 1 afterwards. | Card exchange with either side and a gear engine. |
| `yuefei` | 橘悦翡 | FY_YUEFEI | Riposte: once per round draw 1 when any strike is dodged. Expose: discard 1, an enemy takes +1 strike damage until her next turn. | Expose costs 1 card (source: 2). | A paid debuff that rewards planning two heroes' strikes. |
| `seraphina` | 塞拉菲娜 | FY_SERAPHINA | Aegis: once per round, discard 1, the ally takes 1 less damage. Mend: discard 1 in prep, heal 1. | Aegis lasts until the ally's next turn (source: until her own). | Damage prevention against card cost. |
| `yuntang` | 云棠 | FY_TAOIST_SISTER | Toll: a strike at her costs 1 extra card. Resolve: +1 strike damage at 1 HP. | HP 3 (source 4); Toll limited to 4 per match (source: unlimited); Resolve at 1 HP (source: 2 or less). | A defensive tax and a low-HP threat. |
| `rosa` | 罗莎 | cards_candidate 罗莎 | Echo step: draw 1 when any strike is dodged, once between her turns. Cycle: discard 1 in prep, draw 1. | HP 4 (source 3); Echo step 2 per match (source: 3). | Reactive draw with a per-match budget. |
| `mirei` | 米蕾 | cards_candidate 米蕾 | Bank: discard 1 at end, draw 2 next turn, 3 per match. Hand limit +1. | HP 4 (source 3). | Delayed advantage with a budget. |
| `eli` | 伊莱 | cards_candidate 伊莱 | Mark: an enemy out of reach is in reach this turn. Spark: draw 2 when his strike is dodged, 3 per match. | HP 4 (source 3); Spark draws 2 (source: 1). | Reach play with a consolation engine. |
| `oren` | 奥伦 | cards_candidate 奥伦 | Toll: a strike or duel at him costs 1 extra card, 3 per match. Reach +1. | "Distance to others -1" became reach +1; an attack that cannot pay is not legal (source: it is void and still counts). | A limited tax and a reach passive. |
| `bruno` | 布鲁诺 | cards_candidate 布鲁诺 | Tinker: the first gear each turn draws 1. Hand limit +1. | HP 4 (source 3). | The plainest card of the set; a gear engine with a larger hand. |
| `yechuan` | 叶川遥 | C001 | One stance per turn. Rush: skip the draw, strike limit +2, draw 2 after the first strike. Rest: skip play and discard, draw 4 next turn. | Rush draws 2 (source: 1); Rest draws 4 (source: 3); the judgment phase does not exist here. | Tempo choice between a burst turn and a stored turn. |
| `shenlan` | 深蓝岚 | C010 | Swap: discard 1 or 2 in prep, draw as many. Contest: her card against an enemy's highest rank, the lower loses 1 HP. | Swap is 1 or 2 (source: up to her HP); the opponent's card is shown automatically (its highest rank); a tie costs nobody; she draws 1 when she wins. | The only skill that uses card ranks; risk against information. |
| `kanon` | 花音弦 | C026 | Charge: discard 2 at end, the next turn is a release turn with 2 extra cards. Echo: on a release turn each gain outside the draw phase costs an enemy 1 HP. | Echo hits the enemy with the lowest HP (source: another hero) and at most twice a turn. | A two-turn plan with a pay-off that ignores shields. |
| `haibara` | 灰原奏 | C063 | Heavy: strikes deal more with gear equipped. Invert: skip the draw, the next damage heals. | Heavy is capped at +1 (source: +1 per gear); Invert once per match (source: once per round, 3 per match). | Gear scaling and a defensive read of the opponent's turn. |

The C-series cards appear under their original display names from the source's `presentation`
block. The legacy names in that data that belong to third-party works are not used anywhere.

**Left out.** 卢卡 (a 17-year-old character; left out of a combat card set). 伊蕾娜, 费利克斯 and 诺拉
(each repeats skills already present in 罗莎, 米蕾 and 玛德琳). C007, C013 and C023 (left out on
request). The remaining C-series cards were not needed to reach twenty.

## Balance

Method: the greedy baseline plays both seats; the hero pick and the row are random (so every
card is held about equally often in both rows); seeds 0 to 29,999. A card's number is the average
score of the seat that held it. Numbers were tuned over several passes until every card fell inside
45% to 55%.

N = 30,000 matches. Seat 0 scores 0.501. Draws 0.7%. 11.8% of matches reach the round cap.

| Card | HP | Matches held | Win rate | In front | In back |
| --- | --- | --- | --- | --- | --- |
| 绯月 `feiyue` | 4 | 5,935 | 54.6% | 49.7% | 59.4% |
| 卡斯帕 `caspar` | 4 | 5,820 | 54.2% | 57.6% | 50.7% |
| 罗莎 `rosa` | 4 | 5,906 | 53.0% | 58.5% | 47.3% |
| 玛德琳 `madeleine` | 3 | 5,936 | 52.9% | 45.2% | 60.7% |
| 灰原奏 `haibara` | 4 | 5,943 | 52.8% | 57.0% | 48.7% |
| 奥伦 `oren` | 4 | 6,067 | 52.4% | 61.9% | 42.6% |
| 伊莱 `eli` | 4 | 5,996 | 51.7% | 53.5% | 49.8% |
| 深蓝岚 `shenlan` | 3 | 6,052 | 50.9% | 43.3% | 58.7% |
| 云棠 `yuntang` | 3 | 6,062 | 50.4% | 58.8% | 42.3% |
| 橘悦翡 `yuefei` | 3 | 6,067 | 49.7% | 47.1% | 52.2% |
| 塞拉菲娜 `seraphina` | 4 | 5,979 | 49.6% | 43.1% | 55.9% |
| 云衡 `yunheng` | 3 | 6,002 | 48.8% | 45.4% | 52.1% |
| 叶川遥 `yechuan` | 3 | 6,064 | 48.3% | 39.8% | 57.2% |
| 米蕾 `mirei` | 4 | 6,081 | 47.8% | 50.5% | 45.0% |
| 弗莉 `fuli` | 3 | 6,051 | 47.7% | 45.1% | 50.4% |
| 艾米莉 `emilie` | 3 | 5,937 | 47.5% | 52.9% | 42.0% |
| 白 `bai` | 3 | 6,047 | 47.3% | 39.4% | 55.2% |
| 花音弦 `kanon` | 4 | 6,009 | 47.2% | 45.9% | 48.5% |
| 塞西莉娅 `cecilia` | 4 | 6,029 | 47.1% | 55.8% | 38.4% |
| 布鲁诺 `bruno` | 4 | 6,017 | 46.5% | 49.9% | 43.2% |

With about 6,000 matches per card the sampling error of one number is about 0.65 points, so the
spread from 46.5% to 54.6% is real but small.

What this evidence does and does not show:

- It is balance **under the greedy policy**. A stronger bot may get more out of a card than
  greedy does (greedy uses Rest, Contest and Charge by simple thresholds), so the order of the
  table can change with the player. The numbers were tuned against this one policy only.
- Row matters more than the card: several cards differ by 15 to 20 points between front and back
  (`oren` 61.9% in front, 42.6% in back). Placing the two heroes well is part of the game, and the
  random row in this measurement hides it on purpose.
- With the pick left to greedy (highest total HP) instead of random, seat 0 scores 0.492 over
  2,000 matches. The referee plays every pairing in both seat orders.

`tests/test_arena_duel.py` repeats the measurement on 1,200 matches with a band wide enough for
that sample (every card between 36% and 64%, seat 0 between 44% and 56%).

## Baselines, probes and the size cap

Measured through the public interface (`view` then `apply`), 2,000 matches each:

| Pairing | Seat 0 score | Decisions per match | Rounds | Time per match |
| --- | --- | --- | --- | --- |
| greedy vs greedy | 0.492 | 68.7 | 7.8 | 1.8 ms |
| greedy vs random | 0.909 | 60.5 | 6.4 | 2.5 ms |
| random vs greedy | 0.075 | 61.0 | 6.2 | 2.4 ms |
| random vs random | 0.490 | 77.9 | 7.8 | 4.3 ms |

`max_decisions` is 1,500; the longest match in any run took 169.

The greedy baseline reads the view only. It measures **770 tokens** (65 code lines) with
`trefoil.arena.limits.count_tokens`, counting its one constant table. `token_cap` is **1,900**,
about 2.5 times that.

Probes (each is checked from one view and the action taken, nothing else):

| Probe | Claim | greedy | random |
| --- | --- | --- | --- |
| `heals_when_low` | heals a hero of its own at 2 HP or less before ending a turn in which a dew is playable | 0.99 | 0.51 |
| `hits_weakest` | aims strikes and duels at the legal target with the lowest HP | 1.00 | 0.51 |
| `no_idle_strike` | never ends a turn while a strike is still playable | 1.00 | 0.49 |
| `uses_skills` | uses an open hero skill in the play phase instead of ending the turn with it unused | 0.60 | 0.70 |
| `keeps_dodge` | when discarding down, throws away something other than a dodge | 1.00 | 0.61 |
| `brew_first` | drinks a brew before striking when it holds both | 1.00 | 0.35 |
| `equips_gear` | equips gear into an empty slot instead of ending the turn with it in hand | 1.00 | 0.54 |

`uses_skills` is low for greedy on purpose: it declines skills whose cost it judges too high, and
a probe only reports the habit, it does not say the habit is right.

## Known limits

- Dodges, rescues, duel discards and extra costs are automatic. A bot cannot hold a dodge back or
  choose which card pays a toll; this keeps a match at about 70 decisions and removes bluffing
  around responses.
- In Contest the opponent's card is chosen by rule (its highest rank), not by the opponent.
- The view shows each hero's remaining per-match uses and statuses but not which cards a hero
  discarded earlier; the discard pile is given as counts by type. A bot that wants to count cards
  has to do it from the events and history the referee adds.
- The hero pick is one decision with six options and no information about the opponent.
- Card strength was tuned against one policy, as said above.
