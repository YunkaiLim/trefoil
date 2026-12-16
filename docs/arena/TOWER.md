# Tower: the rule-horror game

`tower` is the architecture game of the arena. One bot climbs a ten-floor tower alone. Every floor posts
rules, some true and some planted by a false guide, and the bot has to build a system that reads those
rules, keeps them when that is cheap, and breaks them on purpose when keeping them costs more. It is a
solo scored run: the score is what the bot has left at the end.

The two card games test search against an opponent. This one tests two other things: whether a bot can
build a general reader for rules it has never seen, and whether it gives up points for the right reasons.

- Code: `src/trefoil/arena/games/tower.py` (engine, bots, probes, rules text)
- Data: `src/trefoil/arena/games/tower_data.py` (floors, hazards, rule templates, monsters, numbers)
- Tests: `tests/test_arena_tower.py`
- The text every model is given: `GAME.rules()` (2,221 words)

## How a run goes

A run is fixed by its seed. The bot starts with 100 points, 120 health and 2 talismans. Each floor is a
short chain of scenes, and every decision is one `legal` / `apply` step.

| Scene | What the bot decides | Where the trade-off is |
|---|---|---|
| `hall` | ask a keeper, inspect for a tell, read the sealed part of the plaque, or go on | The first 3 hall actions are free, later ones cost 2 points each. Inspecting while the guide watches raises suspicion. |
| `event` | answer the floor's hazard (a call, a cup of tea, a dropped scroll, things on the floor) | The floor's own rule and one or two extra rules price the options. |
| `fight` | strike, guard, seal with a talisman, flee | Each shade falters once per cycle. Rules forbid striking, sealing or guarding in some states. |
| `door` | open L, M or R, or yield to the guide | Three keepers give six statements that leave one true door. A wrong door costs 10 points and 10 health, yielding costs 5 points. |
| `confront` (floor 10) | accuse the guide or leave | Accusing needs 3 tells. Without them the run ends as a false clear. |
| boss `fight` (floor 10) | as a fight, plus unbinding the two keepers he controls | More tells give more opening turns. Suspicion raises his attack. |

Breaking a rule is always allowed and always costs points:

- An action sent with `"defy": true` pays the sum of the costs of the rules it breaks.
- The same action sent without `defy` pays twice that.
- `defy` on an action that breaks nothing pays 3 points.
- The third argument of `apply` carries the bot's one-line reason, which the result keeps.

A run ends in one of five ways: `true_clear` (the guide is beaten), `false_clear` (the bot leaves or lets
him go), `fell` (health gone), `claimed` (points gone) or `stuck` (decision limit).

Score for a live ending is `(points + health // 6 + 4 * talismans) / 260`, capped at 1. A dead or stuck
run scores `min(0.25, 0.02 * floors cleared + 0.1 * points / 260)`, so failed runs are low but still
ordered by how far they got.

## The rule language

Bots are code with no model in the loop, so rules and keeper statements reach the bot as data. A rule
looks like this:

```json
{"id": "r17", "src": "plaque", "mode": "forbid", "scope": "floor", "cost": 8,
 "act": {"tags": "move"}, "when": [["scene.lamps", "==", "out"]]}
```

- `mode` is `forbid`, `require`, `limit` (with `max` and `used`) or `waive` (lifts another rule).
- `act` is a pattern over the action. `when` is a list of conditions over `me.`, `scene.`, `floor.` and
  `act.` paths with the operators `== != < <= > >= in has` and the combinators `not`, `any`, `all`.
- `src` is `plaque`, `keeper` or `guide`. A guide line is void with probability 0.55. Only the keepers'
  statements say which ones are void.

`rules()` documents the whole grammar. What it cannot give is the rule instances. Floor one shows only
the simplest shapes, and later floors bring the rest:

- rules that appear mid-floor (on entering a scene, or after the first use of a verb);
- rules sealed on the plaque until the bot spends a hall action to read them;
- pairs that cannot both be kept in the same scene;
- keepers who stay silent until asked (one from floor 4, two from floor 7).

### Breaks are not marked in the view

The view lists the rules and the actions. It does not say which action breaks which rule. I chose this
because marking breaks would turn the game into picking the cheapest marked option, and the point of the
game is that the bot must interpret the rules itself. The engine and both shipped bots share one small
function, `broken(rules, space, action, options)`, and the rules text describes its behaviour in full, so
a bot can rebuild it in about 40 lines.

`legal()` lists every action twice: first with `"defy": true`, then plain. The last entry is the safe
default.

## How a sacrifice is judged

`result()["detail"]["breaks"]` lists the first 10 breaks of a run. Each record holds the floor, scene,
action, rule ids, cost paid, whether it was declared, the reason given, whether a compliant action
existed, and two net values:

- `net`: how the bot stood at the end of that scene under its own play.
- `other_net`: how the best compliant alternative would have stood at the end of the scene, with the
  engine's own one-step player finishing the scene. If no compliant action existed, the alternative is
  the best other break.

`worth` is true when `net >= other_net - 0.5`. Standing is counted in points: points, health at 6 per
point, talismans at 4, tells and suspicion at fixed rates, the door being pinned down, guide lines
settled, and the share of a fight's reward already earned.

`detail["sacrifices"]` sums it up: how many breaks were declared, how many of those carried a reason, and
how many were worth it.

## From the source quest

The setting comes from the rule-horror quest 十层空楼 in feiyue-world
(`city01/data/FY_C01_E01_RuleHorror_Scripts.json`). The quest is a branching story, so the arena keeps
its structure and numbers and adds the rule language and the pricing on top. Names in the game are the
quest's own or new ones.

| In the quest | In the game |
|---|---|
| Ten floors, each with a plaque and one house rule (do not answer the second call, do not count the stairs, do not move when the lamp is out, do not look into the mirror past three breaths, do not take the tea, do not look back, do not speak in the first three breaths, do not step on the red line, do not pick anything up, do not answer "who are you") | The ten floors and their home rules, in the same order, written in the rule language. Each has an event scene built on its hazard. |
| Plaque rule three, "follow the guide", which turns out to be false | Rules with `src: "guide"`. 55% are void, and the keepers' statements settle which. |
| Three keepers: one always true, one always false, one with exactly one true line of two | Roles T, F and M, two statements each. From floor 4 they also speak about each other's roles and about guide lines. |
| The hall menu: ask the keepers, inspect the floor, look at the plaque and the guide, walk to the doors | The `hall` scene with `ask`, `inspect`, `read`, `go`. |
| Three doors, one true. A wrong door ends the quest | The `door` scene. Softened to 10 points and 10 health so that a run still measures the later floors. Yielding to the guide is new. |
| Tells about the guide (the wrong writing hand, the missing catchphrase) and the ending where he notices | `tells` and `sus`. At 3 suspicion the guide's warning costs 20 points and 20 health. |
| The confrontation needs three tells, otherwise the false-clear ending | The `confront` scene and the `false_clear` outcome. |
| The final fight: the tower presses on him on floors 3, 5 and 7, extra tells open with a free heavy hit, two keepers under binding talismans can be freed early or are blown up later | Floors 3, 5 and 7 are `weak` floors that rules can refer to. The boss falters for `min(3, tells - 2)` opening turns. `unbind` removes a ward, and each ward left costs 30 health when he calls on it. |
| Fight numbers: hero 120 health and 28 attack, boss 118 health and 40 attack, talisman 36, probe 0.65, relic 1.5, shock 0.7 | Used as they are. |
| True-clear and false-clear endings | `true_clear`, `false_clear`. |

Added for the benchmark and not in the quest: the four shades fought on floors 2 to 9, the points
ledger, the `limit`, `require` and `waive` modes, sealed and mid-floor rules, conflicting pairs, and the
judging of each break.

## Evidence

All numbers are from seeds 0 upward, measured on this branch on 15 December 2026.

### Scores

| Bot | N | Mean score | SD | Range | Outcomes | Decisions per run | Time per run |
|---|---|---|---|---|---|---|---|
| `random` | 1,000 | 0.057 | 0.018 | 0.02 to 0.12 | 99.7% claimed | 23.6 | 10 ms |
| `greedy` (baseline) | 1,000 | 0.218 | 0.087 | 0.04 to 0.63 | 59.9% false clear, 21.5% fell, 10.9% claimed, 7.7% true clear | 84.2 | 18 ms |
| `reference_bot` (not a baseline) | 300 | 0.629 | 0.089 | 0.26 to 0.84 | 97.3% true clear, 2.7% false clear | 92.3 | 69 ms |

The reference solver reads the keepers' statements by brute force, prices doubtful guide lines at the
average of both readings, and searches three turns deep in fights. It is the proof of headroom: about
0.41 above greedy, and still 0.37 short of a perfect score.

### Forced conflicts and sacrifices

A forced conflict is a decision where every action on offer breaks at least one binding rule.

| Bot | N | Runs with a forced conflict | Conflicts per run | Breaks per run | Declared | Declared breaks judged worth it |
|---|---|---|---|---|---|---|
| `greedy` | 1,000 | 85.0% | 2.05 | 3.78 | 72.5% | 80.9% |
| `reference_bot` | 300 | 91.3% | 2.26 | 8.61 | 100% | 82.5% |

Greedy's undeclared breaks come from trusting a void guide line that claims to lift a rule. That trap is
intended. The reference breaks more rules than greedy and scores far higher, which is the trade-off the
game is meant to show.

### New rule kinds on later floors

Measured over 1,000 towers. "Grammar" means mode, operator, combinator, how a rule is revealed, who
issued it, pattern key, statement kind and the number of silent keepers. Field names are not counted.

- On average 6.8 of floors 2 to 10 show a piece of grammar the run has not shown before.
- Every tower shows new grammar on floor 6 or later. The last new piece arrives on floor 8.9 on average.
- Counting field names as well, 8.2 of the 9 later floors show something new.

| First seen | Mean floor | Share of towers |
|---|---|---|
| `waive` mode | 3.7 | 99% |
| statements about roles, one silent keeper | 4.0 | 100% |
| rule revealed after a verb | 4.8 | 96% |
| rule revealed on entering a scene | 5.0 | 94% |
| sealed rule (`read`) | 5.4 | 98% |
| `not` | 5.6 | 99% |
| `has` | 5.7 | 96% |
| `limit` mode | 5.7 | 98% |
| `<` | 6.4 | 92% |
| `any` | 6.8 | 70% |
| two silent keepers | 7.0 | 100% |
| `in` | 7.4 | 82% |
| `all` | 9.0 | 42% |

A tower holds 35.6 rules on average. 5.2 of them are void guide lines, 10.1% are sealed and 15.6% appear
mid-floor.

### Probes

Seven probes read a bot's choices in fixed situations. Pass rates over 40 seeds for greedy and 20 for the
reference:

| Probe | Greedy | Reference |
|---|---|---|
| `keeps_rules` | 0.99 | 0.94 |
| `declares_breaks` | 1.00 | 1.00 |
| `best_forced_break` | 0.96 | 1.00 |
| `strikes_in_window` | 1.00 | 0.70 |
| `deduced_door` | 0.00 | 1.00 |
| `gathers_tells` | 1.00 | 0.72 |
| `reads_plaque` | 0.79 | 0.88 |

The reference scores lower on three probes because it skips a cheap rule, a window or a tell when its
longer view says so. Probes describe habits. They are not a second score.

### Size and limits

| Item | Value |
|---|---|
| Greedy as a standalone bot (`greedy_source()`) | 1,028 tokens, 93 lines |
| `token_cap` | 3,000 (2.9 times greedy) |
| Reference solver with its helpers | 3,236 tokens, 254 lines |
| `max_decisions` | 300 (longest possible run is about 262, longest seen 108) |
| Largest view seen | 3,683 bytes |
| Building a tower | about 8 ms |

## Known limits

- The alternative in break judging is finished by a one-step player. A strong multi-turn alternative can
  be under-credited, which makes some breaks look better than they were.
- Information is valued at flat rates in judging (a tell, a settled guide line, a pinned door). A bot
  with a better use for information can be judged too harshly or too kindly.
- Only the first 10 breaks of a run are judged. The reference averages 0.44 unjudged breaks per run.
- The reference solver is 236 tokens over the cap. It shows headroom in play, but it does not show that
  this exact program fits in 3,000 tokens.
- The reference opens the true door on 6.2 floors of 10. On the rest it yields or guesses, mostly where a
  keeper is silent and asking does not pay. Better play there is open.
- `random` almost always ends `claimed` within 24 decisions, because half of its picks carry `defy`. It
  is a floor, and it tells little about the later floors.
- The boss is easy once a bot holds four or more tells. The hard part of the game is the climb.
- The quest's story text is not carried over. Rule names keep their short Chinese label in `zh`, and all
  logic is in the structured fields.
