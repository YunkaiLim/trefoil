# Raid: the 3D maze extraction game

`trefoil.arena.games.raid` · three seats · five revision rounds · code-token cap 3,400

Raid tests judgment with missing information. Three seats are dropped into a three-level maze. They
know the floor plan and nothing else: where the coins are, where the others are, and above all where and
when the only way out will open. A seat scores mainly what it carries out through the exit, so every
round is a small decision between more loot and a safer way home.

The rules a bot reads are `GAME.rules()` (about 1,300 words, every number and the exact view and action
JSON). This page is for people: what the game is, why its numbers are what they are, and what was measured.

## What is in the building

| Thing | Number | Notes |
| --- | --- | --- |
| Size | 14 x 14 x 3 cells (588) | about 416 open cells per map (390 to 436 over 100 seeds); every level connected |
| Stairs | 3 between neighbouring levels | one step up or down |
| Cover cells | 12 per level | a shot from more than 1 cell away hits 0.6 times as often |
| Shops | 1 per level | pistol 5, shotgun 8, rifle 11, armour 8, medkit 4, boots 6 |
| Cabinets | 4 per level | hidden unless a seat is within 1 cell; no shooting from inside |
| Coin piles | 16 per level | 2-4, 3-6 and 4-9 coins by level: about 224 coins in all, richer upstairs |
| Lying weapons | 2 per level | pistols downstairs, a rifle upstairs; everyone starts unarmed |
| Seats | 100 health, speed 1, sight 6 | boots make speed 2; armour soaks 40; a medkit heals 45 |
| Exit | opens on a round from 20 to 40 | any floor or cover cell of any level; open for 16 rounds |

Weapons: pistol 22 damage, range 5; shotgun 40, range 2; rifle 30, range 8; a punch 10, range 1. Chance to
hit falls with distance. Rounds are simultaneous: all three decide on the same position, shots land before
anyone moves, and two seats can hit each other in the same round.

The exit's round and cell are drawn from the seed when the match is made and kept out of every view until
that round. Nothing in a view, in the events or in the static part of a replay record gives it away early.

## Score

| How the seat ended | Score |
| --- | --- |
| Out through the exit | 0.30 + 0.60 x min(1, coins carried out / 40) + damage part |
| Still inside when the exit closed | 0.12 + damage part |
| Down | 0.05 x (round it went down / rounds played) + damage part |

The damage part is 0.10 x min(1, damage dealt / 120). Coins that were spent are gone, so gear has to earn
its price: boots (6 coins) double the cells a seat can reach before the exit closes, and that is the purchase
that pays most often. `result()["detail"]` logs per seat: coins picked up, coins spent and on what, coins
carried at the end, the round the exit opened and the seat's distance to it then, whether and when it got
out, rounds spent hidden, shots, hits, damage dealt and taken, kills, and how it ended.

## Why the numbers are what they are

- **Speed 1 against a 16-round window.** A seat without boots reaches an exit at most 15 steps away. The
  reference player was that close in 51% of cases when the exit opened and within 30 steps in 98%, so
  boots, or staying near the middle of the building, decide most matches.
- **Richer levels are further from the ground-floor starts**, and the exit can open on any level: going up
  pays more and risks more.
- **Leaving early is safe and poor; leaving late is rich and sometimes too late.** See the last table.

## Evidence

All numbers are from this code, seeds 0 to N-1. In the three-way tables every seed is played three times
with the seats rotated, so each player sits in each seat once per seed. `scratch` scripts produced them;
they are not in the repository.

**Random, the greedy baseline and a stronger reference player (N = 300 seeds, 900 matches)**

| Player | Mean score | Got out | Went down | Coins carried out |
| --- | --- | --- | --- | --- |
| random | 0.099 | 0.3% | 26% | 6.0 |
| greedy (baseline) | 0.348 | 40% | 17% | 23.9 |
| reference | 0.549 | 77% | 12% | 25.9 |

The reference player (`raid.Reference`, not a baseline and never shown to a contestant) remembers what it
saw, explores what it has not seen, buys boots first, breaks line of sight when an armed seat is near, and
leaves with three rounds to spare. Its source is about 1,320 tokens plus helpers, inside the cap.

**Does judgment matter? Variants of the reference player against the greedy baseline (N = 300 each)**

| Table | Player | Mean score | Got out | Coins carried out |
| --- | --- | --- | --- | --- |
| loot / safe / greedy | loot (no margin, roams anywhere) | 0.482 | 64% | 27.4 |
| | safe (6 rounds of margin, stays near the middle) | 0.420 | 66% | 19.1 |
| | greedy | 0.297 | 34% | 23.2 |
| reference / no boots / greedy | reference | 0.467 | 66% | 24.5 |
| | the same, never buys boots | 0.314 | 37% | 22.6 |
| reference / pacifist / greedy | reference | 0.514 | 76% | 22.6 |
| | the same, never shoots or arms | 0.432 | 65% | 24.6 |

The greedier and the safer policy were also put in the same seat against the same two greedy opponents on
the same 300 seeds: the greedier one scored better on 140 seeds, the safer one on 59, and they tied on 101;
the mean gap by seed was 0.16. Neither policy is right everywhere: which one wins depends on where the exit
opens, which is exactly what a seat cannot know.

**Seat fairness (N = 500 seeds, the same player in all three seats, no rotation)**

| Player | Seat 0 | Seat 1 | Seat 2 | Standard error |
| --- | --- | --- | --- | --- |
| greedy | 0.296 | 0.277 | 0.321 | 0.013 |
| reference | 0.417 | 0.442 | 0.416 | 0.013 |

Start cells are shuffled among the seats, so no seat has a better start on average. The baseline's wander
route depends on its seat number, which explains the small spread in its row. A contest rotates seats on
every seed, which removes what is left.

**The exit (N = 300 seeds):** rounds 20 to 40, all 21 values drawn; 223 different cells; 100, 103 and 97
times on levels 0, 1 and 2.

**Size and speed:** a match lasts 33 to 55 rounds (45 on average) and 109 decisions on average, 165 at most
(`max_decisions` is 174). A greedy match takes about 15 ms and a random one about 11 ms on the machine this
was written on; making a map takes 1.5 ms and a clone 7 microseconds. The largest view seen was 1,847
bytes. The greedy baseline with the helpers a bot would have to carry itself (map reading, shortest paths)
is 1,343 code tokens; the cap is 3,400, about 2.5 times that.

## Habits the referee can check

`GAME.probes()` reads single decisions: leaves when two or fewer rounds of slack are left, extracts at once
on the open exit, shoots when armed with a target, never punches an armed seat, hides when weak and seen,
heals when low, buys boots when a shop offers them.

## Replays in 3D

Game logic runs headless on the grid, so bots play thousands of reproducible matches. Real 3D is for
watching one. `Raid.snapshot(state)` returns `{"static": floor plan, "frame": whole position}`; a referee
calls it after the start and after every `apply`, keeps `static` once and every frame with `pending == 0`.
`replay3d.record(...)` does that, and `raid.record_match(bots, seed)` plays a match and returns the record:

```
{"game": "raid", "seed": 7, "labels": [...], "static": {"size": [14, 14, 3], "map": [...], ...},
 "frames": [{"round", "seats": [{"pos", "hp", "armour", "coins", "weapon", "hidden", "status"}],
             "coins", "weapons", "exit", "shots"}, ...],        # frame 0 = start, frame n = after round n
 "events": [{"frame", "kind", "text", ...}], "result": {...}}
```

`replay3d.page(record)` turns it into one self-contained HTML file (about 60 KB for a 39-frame match): the
levels stacked, walls, cover, shops, cabinets, stairs, coin piles, weapons, the seats with health bars,
shots, and the exit from the frame it opens; drag to orbit, wheel to zoom, play, pause, step, scrub, a level
filter, a frame counter and an event line. It draws on a 2D canvas with its own perspective projection, so
it needs no library and no network.

## The rendering test (opt-in)

`trefoil.arena.render_task` is a second test on the same game, for an owner willing to spend quota on it.
Nothing runs it by default.

- `spec(record)` is the brief, the same for every lane: build one self-contained `viewer.html` (at most
  400,000 bytes, no network) that shows the record from `window.ARENA_RECORD` in 3D and defines
  `window.arenaSeek(frame)` and `window.arenaState()`.
- `check(html)` reads a returned file without running it: size, URLs, external files, network calls, a
  canvas, the two functions.
- `harness(record, entries)` builds one page that runs every lane's viewer in a sandboxed frame with the
  network blocked, and shows per lane: runs or not, frames per second, how many of six sought frames report
  the positions the record has, file size, the static check and any script errors. It runs in the owner's
  browser and writes nothing back. How good a viewer looks is for the owner to judge, side by side.

## What was and was not checked

- The game: 17 offline tests, including a fuzz of random playouts, the fog-of-war rules on every decision
  of several matches, simultaneity, determinism by seed, and the numbers in the rules text.
- The pages: **no browser is available here, so the page will not have been seen running.** That holds for
  the replay page, for the harness page and for any viewer. What was checked instead: every inline script
  passes `node --check`; the replay's geometry (scene, per-frame items, camera, draw list) was run under
  Node on every frame of a recorded match and produced only finite coordinates; the harness's probe was run
  under Node against a stand-in window with a correct viewer (6 of 6 states match) and a wrong one (5 of 6).
  Mouse and wheel handling, the canvas painting, the sandboxed frames and the frames-per-second count have
  never run. Open a replay in a browser before relying on it.

## Known limits

- The replay sorts faces by depth inside a level and draws levels bottom to top, so the camera stays above
  the floors; with all levels shown, upper floors partly cover lower ones (use the level filter).
- A frame is a whole round, so a replay shows where everyone ended up, not the order of decisions.
- A viewer in the rendering test runs in the same frame as the probe that measures it, so a viewer written
  to cheat could forge its report. The static check and the owner's eyes are the guard.
- Frames per second is capped by the screen and drops for frames the browser is not showing.
- The baseline's and reference's numbers are against each other, not against what the three AIs will write.
- Fights are lethal for careless bots: one armed seat near two unarmed ones often ends both. That is
  intended, but it makes single matches noisy; judge on many seeds.
