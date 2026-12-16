# Pet skirmish (`skirmish`)

The algorithm game of the arena: three seats, two pets each, one 7x7 board. Nothing is hidden and
there are no dice, so a result comes from drafting, positioning and arithmetic alone.

**What this is and is not.** The ten pets, their elements, traits, skill names, the element chart,
the three battle fields and the speed bar come from the pet battle in the owner's feiyue-world
project (`city01/data/FY_C01_Wild.json`, region one). That game's own battle code is not part of
Trefoil. `skirmish` is a new, small engine written for the arena, and the numbers were re-tuned
here by simulation for a three-seat fight. A result in this game says nothing about how a pet
performs in the original game.

- Code: `src/trefoil/arena/games/skirmish.py` (engine, greedy yardstick, probes, rules text, table
  generators)
- Data: `src/trefoil/arena/games/skirmish_data.py` (pets, skills, element chart, arenas, constants)
- Tests: `tests/test_arena_skirmish.py`
- The text every model is given: `GAME.rules()` (about 2,700 words, built from the data, so the
  text and the engine cannot drift apart)

## What it asks of a bot

| The owner asked for | Where it is in the game |
|---|---|
| different fields | Four arenas. Three carry a source field (草坪, 水, 树林): a pet whose type matches takes x0.75. 石庭 has none. |
| positions | Start cells near a corner, chosen by the seat. Cover (x0.8 against attackers 2 or more cells away), high ground (+1 reach), water (2 movement, soaks). |
| bonuses | Flank x1.2 when your other pet is next to the target. Link x0.9 when the target's other pet is next to it. |
| skill combinations | A pet carries its basic skill and 2 of 4 specials. Statuses set up other skills: soaked raises volt damage and lets a frost hit root; mark raises the next hit; two skills have their own bonus against rooted or chilled targets. |
| stacking | atk, def and spd stages from -2 to +2, 25 % a step, which lapse after three activations. Multipliers multiply. |
| use of cells, distance | Four-direction walking, Chebyshev reach from 1 to 4, blocks, pushes into walls, a ring that closes at clock 36 and 60. |
| speed | A speed bar decides who acts next. Chill, spd stages and one trait change it; one skill refunds part of the bar. |
| energy | One pool per seat for both pets: 2 at the start, +1 per activation, capped at 8. Skills cost 0 to 3. Waiting or a knockout adds more. |
| a three-way fight for first place | Points for damage dealt, plus a bonus for the last seat standing and a smaller one for the seat that fell last. Scores are 1, 0.5 and 0. |

A match has four phases: draft (snake order 0, 1, 2, 2, 1, 0), loadout, placement and battle. Each
activation is two decisions, a move and an action, and the last entry of `legal` is always the
safe default (stay, then wait). The seed picks the arena, which corner each seat gets, and two of
the ten pets that sit this match out. That gives 1,080 different set-ups, so two bots that never
change still meet in many different matches.

## The ten pets

All ten are ordinary species of the source table. None is one of its legendary candidates. Types,
trait names and skill names are the source's. Defence and speed stay close to the source values.
Health was raised across the board because the source numbers are for a short menu battle, and
health and attack were then tuned on the two tables below.

| Pet | Types | Role | Source stats (hp/atk/def/spd) | Here | Adapted |
|---|---|---|---|---|---|
| ink_turtle 砚龟 | tide/stone | fortress, slowest | 80/44/80/30 | 191/49/80/34 | Trait keeps the stone resistance and adds that it cannot be pushed. |
| spark_ferret 闪电鼬 | volt | striker, fastest | 56/58/43/81 | 128/65/44/81 | Trait unchanged (volt x1.2). |
| zheng 狰 | ember/stone | bruiser | 64/70/50/70 | 111/65/52/68 | Trait unchanged (ember x1.2). |
| moss_lynx 苔纹猞 | grove | hunter, root combos | 62/61/52/67 | 121/61/52/67 | Trait unchanged (grove x1.2). `forest_pounce` gains x1.3 on rooted targets. |
| frost_hare 霜绒兔 | frost | harrier, chill and push | 53/48/44/79 | 146/56/46/75 | The low-health speed trait is x1.2, not x1.4. `snowball_roll` pushes and splashes. |
| luan 鸾鸟 | gale/ember | flier | 56/60/44/78 | 140/71/44/78 | The source trait (acts first in the old turn mode) became a 400 head start on the speed bar, and it flies over blocks and pets. |
| komainu 狛犬 | stone/lune | guardian | 76/56/74/40 | 151/55/74/40 | Keeps the stone resistance. Its ally's link is x0.85. `spine_guard` returns 30 % of melee damage. |
| baize 白泽 | lune/grove | sage, heals and weakens | 72/52/66/60 | 107/45/64/60 | Keeps the lune resistance and gains 3 % health at each activation. Its heal (柳歌) and its attack-lowering 直呼其名 are from its source move list. |
| fuzhu 夫诸 | tide/gale | tide caller | 60/52/50/72 | 112/55/50/72 | Trait unchanged (tide x1.15). `rain_veil` soaks a group. |
| huiji 灰霁 | frost/lune | warden, slows | 70/60/62/58 | 108/54/62/58 | Keeps the lune resistance. `moon_patrol` gains x1.5 on chilled targets. |

Each pet's five skills are picked from its own source move list (`boulder_toss` and `gale_blade`
are zheng's and fuzhu's copies of 落石 and 风刃, kept apart so that their reach can differ). Reach follows the source board
data where a skill has it, and power stays near the source value. Energy costs were set here. The
source's chance effects (for example a 30 % chill) became fixed effects or were dropped, because
this game has no dice.

## Balance

Both tables come from the greedy yardstick playing itself. They can be regenerated with
`skirmish.matchups(3)` and `skirmish.trio_scores(1500)`, which take about a minute together.

### One pet against one pet

Each pair plays 72 games: 4 arenas, 3 x 3 start cells, both sides. A cell is the row pet's mean
score against the column pet. Bold is a clear win (0.65 or more). A clear loss is 0.35 or less.

| row vs column | turtle | ferret | zheng | lynx | hare | luan | komainu | baize | fuzhu | huiji | mean | beats | loses to |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| ink_turtle 砚龟 | - | 0.25 | **1.00** | 0.00 | **1.00** | **1.00** | **0.75** | 0.00 | 0.42 | 0.12 | 0.50 | 4 | 4 |
| spark_ferret 闪电鼬 | **0.75** | - | 0.36 | 0.00 | 0.00 | **0.75** | 0.00 | 0.50 | **1.00** | **0.75** | 0.46 | 4 | 3 |
| zheng 狰 | 0.00 | 0.64 | - | **1.00** | **1.00** | **0.71** | 0.00 | **1.00** | 0.00 | **0.72** | 0.56 | 5 | 3 |
| moss_lynx 苔纹猞 | **1.00** | **1.00** | 0.00 | - | 0.00 | 0.00 | **1.00** | **0.69** | **0.94** | 0.31 | 0.55 | 5 | 4 |
| frost_hare 霜绒兔 | 0.00 | **1.00** | 0.00 | **1.00** | - | 0.04 | **1.00** | **1.00** | **1.00** | **0.75** | 0.64 | 6 | 3 |
| luan 鸾鸟 | 0.00 | 0.25 | 0.29 | **1.00** | **0.96** | - | 0.00 | **1.00** | 0.56 | **1.00** | 0.56 | 4 | 4 |
| komainu 狛犬 | 0.25 | **1.00** | **1.00** | 0.00 | 0.00 | **1.00** | - | 0.00 | 0.25 | 0.22 | 0.41 | 3 | 6 |
| baize 白泽 | **1.00** | 0.50 | 0.00 | 0.31 | 0.00 | 0.00 | **1.00** | - | 0.28 | 0.03 | 0.35 | 2 | 6 |
| fuzhu 夫诸 | 0.58 | 0.00 | **1.00** | 0.06 | 0.00 | 0.44 | **0.75** | **0.72** | - | 0.64 | 0.47 | 3 | 3 |
| huiji 灰霁 | **0.88** | 0.25 | 0.28 | **0.69** | 0.25 | 0.00 | **0.78** | **0.97** | 0.36 | - | 0.50 | 4 | 4 |

Every pet clearly beats at least two others and clearly loses to at least two. Most cells are near
0 or 1 because the game has no dice: once two pets and their loadouts are fixed, the arena and the
start cells change the outcome only in close pairings. The pattern follows the element chart. Stone
answers volt, ember and gale (komainu over ferret, zheng and luan). Tide answers ember and stone
(turtle and fuzhu over zheng). Grove answers tide and stone (lynx over turtle, komainu and fuzhu).
Frost answers grove, and ember answers frost.

| Pet | Counters | Countered by |
|---|---|---|
| ink_turtle 砚龟 | zheng, hare, luan, komainu | ferret, lynx, baize, huiji |
| spark_ferret 闪电鼬 | turtle, luan, fuzhu, huiji | lynx, hare, komainu |
| zheng 狰 | lynx, hare, luan, baize, huiji | turtle, komainu, fuzhu |
| moss_lynx 苔纹猞 | turtle, ferret, komainu, baize, fuzhu | zheng, hare, luan, huiji |
| frost_hare 霜绒兔 | ferret, lynx, komainu, baize, fuzhu, huiji | turtle, zheng, luan |
| luan 鸾鸟 | lynx, hare, baize, huiji | turtle, ferret, zheng, komainu |
| komainu 狛犬 | ferret, zheng, luan | turtle, lynx, hare, baize, fuzhu, huiji |
| baize 白泽 | turtle, komainu | zheng, lynx, hare, luan, fuzhu, huiji |
| fuzhu 夫诸 | zheng, komainu, baize | ferret, lynx, hare |
| huiji 灰霁 | turtle, lynx, komainu, baize | ferret, zheng, hare, luan |

### Three seats

1,500 random splits of six pets into three teams, each split played in its three seat rotations:
4,500 matches. Mean clock 55.4 activations, 15 matches reached the cap of 120.

| pet | mean score when on a team |
|---|---|
| ink_turtle 砚龟 | 0.507 |
| spark_ferret 闪电鼬 | 0.461 |
| zheng 狰 | 0.452 |
| moss_lynx 苔纹猞 | 0.448 |
| frost_hare 霜绒兔 | 0.530 |
| luan 鸾鸟 | 0.498 |
| komainu 狛犬 | 0.550 |
| baize 白泽 | 0.575 |
| fuzhu 夫诸 | 0.466 |
| huiji 灰霁 | 0.514 |

Seat means after rotation: 0.500, 0.501, 0.500. Every pet sits between 0.448 and 0.575, inside the
band of 0.42 to 0.58 that the tuning aimed for. The two tables do not rank the pets the same way:
baize and komainu are the weakest alone and the best on a team, because healing, the link bonus
and a high defence matter more when two enemies choose their target.

Full matches with the draft, 600 seeds: three greedy bots score 0.507, 0.498 and 0.494 by seat, and
every pet is drafted between 269 and 460 times. With a random draft and greedy play over 2,000
seeds the seats score 0.487, 0.518 and 0.495. One greedy bot against two random bots scores 0.999.

## Scoring, and why it is not plain elimination order

The first version ranked seats by elimination order alone. In a three-way fight that rewards the
seat that stays out of it: with the greedy yardstick, slow pets with high defence finished far
ahead (ink_turtle 0.66, baize 0.83) and the three fast pets far behind (about 0.30 each), and no
set of pet numbers fixed both tables at once. Scoring the damage a seat deals, measured in target
healths, and adding +0.5 for the last seat standing and +0.2 for the seat that fell last, keeps
"win the fight" as the largest single prize and stops waiting from being the best plan. The
ring does the rest: the outer ring of cells turns deadly at clock 36 and the next ring at 60.

`SURVIVOR_POINTS` and `RUNNER_UP_POINTS` in the data file set the two bonuses. Setting them far
above the damage a seat can deal (for example 100 and 50) gives elimination order back, with
damage as the tie-break.

## Yardsticks, size cap and probes

- `random` picks any legal action.
- `greedy` looks one step ahead with no search: it values a hit by the share of the target's health
  it removes, moves to the cell with the best hit, and avoids the ring. Its draft adds a little
  chance fixed by the view, so that its teams differ between set-ups.
- The greedy source is 1,916 code tokens (`limits.count_tokens`, 150 lines). `token_cap` is 4,750,
  about 2.5 times that. The view carries every number of the pets and skills in the match, so a
  bot does not have to copy the tables to fight. It still has to carry the element chart and
  whatever it wants to know for the draft.
- Probes, each checked from one view and the action taken: `super_effective`, `focus_lowest`,
  `avoid_ring`, `stay_together`, `take_cover`, `spend_big`, `combo`.

A match between greedy bots takes about 13 ms and 130 decisions. The largest view is about 4.8 KB.
`max_decisions` is 270.

## Known limits

- Balance was measured with one yardstick. A bot that searches may find pets or loadouts that the
  greedy bot undervalues, the buff skills above all, which the greedy bot rarely uses well.
- frost_hare has the best one-on-one mean (0.64, six clear wins) and baize the worst (0.35). Both
  are inside the stated rule, and both are near the middle in three-seat play, but they are the
  first two to look at in a retune.
- One-on-one results are mostly 0 or 1, so a small change of a number can flip a whole cell. The
  tests use looser bands than the tables for that reason.
- The one-on-one mode exists only for the table (`duel_state`). It is not a registered game.
- With no dice, the same three bots in the same seats and set-up always play the same match.
  Variety comes from the 1,080 set-ups and from seat rotation.
