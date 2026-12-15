# The arena

Four small games in which each lane writes a bot under a size cap, the bots play each other by the hundred, and a report shows how each lane's bot played. The owner's request is quoted in full in [REQUIREMENTS.md](REQUIREMENTS.md) ("v1.3 owner requirements"); the decisions are D57 to D63 in [DECISIONS.md](DECISIONS.md).

## What it measures, and what it does not

It measures how well a model reads a rulebook, reasons about a game it has not seen, and writes a small correct program from a specification, and whether what it says its program does is what the program does.

It does not measure long coding tasks in a real repository, work with tools, or work that takes hours. It is not a ranking of the models. And the step where a model writes its bot still runs inside each vendor's own tool (Claude Code, Codex, Antigravity), with that tool's own system prompt, file access and habits, so part of any difference between two lanes belongs to the tool around the model, not to the model. The matches themselves are the same for everyone: same rules text, same seeds, same seats in turn, same clock.

Nothing in Trefoil routes, seats or scores a lane by an arena result. The page ends in a "seat hint"; it is a reading of games for the owner, and it is withheld when the data is thin or the lead is small.

## The games

| Name | Game | Seats | Bot cap (code tokens) | Revisions | What it leans on | Details |
|---|---|---|---|---|---|---|
| `duel` | Card duel: 20 hero cards, hidden hands, a shared deck | 2 | 1,900 | 2 | reading the other seat, timing, counting | [arena/DUEL.md](arena/DUEL.md) |
| `skirmish` | Pet skirmish: 10 pets, 4 arenas, three seats with 2 pets each | 3 | 4,750 | 2 | position, range, speed order, energy, a three-way fight | [arena/SKIRMISH.md](arena/SKIRMISH.md) |
| `tower` | The empty tower (规则怪谈): ten floors of written rules, keepers and shades | 1 | 3,000 | 2 | building one system for many rules; choosing which rule to break and saying why | [arena/TOWER.md](arena/TOWER.md) |
| `raid` | Maze raid: a three-level maze, coins, a shop, cabinets, an exit that opens once | 3 | 3,400 | 5 | judgment under an unknown deadline: greed against safety | [arena/RAID.md](arena/RAID.md) |

The cards, pets and the tower's setting are adapted from the owner's feiyue-world project, which he confirmed may be public. Each game is a new small engine written here; the original game's own engine is not part of Trefoil, and a result here says nothing about balance in the original. Each game's page gives the content list, the reasons for the picks and the simulation evidence for balance.

Every cap is two and a half to three times the size of that game's greedy baseline, so a bot has room for a real idea and no room for a table of answers.

## How a contest goes

1. **Round 0.** A lane gets a folder outside the project with `RULES.md` (the complete rules, built from the same data the engine runs on), `TASK.md` (the interface, the limits, what to hand in) and `arena.json` (which game, lane and round the folder is for). It hands in two files: `bot.py` and `plan.json`.
2. **The check.** The bot is read, not run: size in code tokens, imports from a short list, no files, network, `eval`, `exec` or double-underscore names. A rejected hand-in is kept as rejected and does not use up a round.
3. **Play.** `trefoil arena play` runs every stored bot and two baselines (random and greedy) on fixed seeds, every seat order. This spends no model calls. Each match goes into `.trefoil/arena/matches.jsonl`.
4. **Revision rounds.** For its next round a lane's folder also holds `previous_bot.py`, `previous_plan.json`, `my_results.json` (its scores by table; other lanes' bots are only called "rival") and `my_matches/` (a few of its own matches as its bot saw them, its worst and its best). It never sees another bot's code or another seat's view. `duel`, `skirmish` and `tower` have 2 revisions, `raid` has 5.
5. **Report.** `trefoil arena report` prints the numbers; `trefoil arena site` writes the playground page.

`plan.json` holds a paragraph on how the bot plays, `claims` (for each habit the game names: does your bot do this, true or false) and `forecast` (how often it will finish ahead of each baseline). The claims and the forecast are checked against what the bot then does.

### The bot

One Python file that defines `choose(view)`. `view` is the JSON the rules describe: what that seat may know, `view["legal"]` (every legal action), `view["events"]` (what happened since its last decision) and `view["history"]` (its own last decisions). It returns one legal action or its index, optionally with a `"why"` line. Anything else counts as an illegal move and the game's safe default is played.

A bot runs in a child process with a short list of builtins and imports (`bisect`, `collections`, `copy`, `functools`, `heapq`, `itertools`, `math`, `operator`, `random`), 250 ms per decision, 5 s to load and, on Linux and macOS, a 256 MB memory limit. A bot that runs over its clock or crashes is stopped for the rest of that match. This is a guard rail against mistakes and casual cheating, not a security boundary: do not run a bot from someone you do not trust.

### Live play, for comparison

`trefoil arena play --game G --live LANE` lets the lane itself play a few matches, one model call per decision, against the baselines. It is slow and costs quota for every decision, so the default is 2 matches of at most 150 calls each, and the command asks first with the number of calls. The report shows the live result next to the same lane's bot on the same seeds.

## What the report shows

Per game and lane, each number with its n and, for scores, an interval:

- **Play:** mean score, the same against the baselines only, and head-to-head shares.
- **Improvement:** the score of every round's bot, so a revision that made things worse shows.
- **Discipline:** illegal answers, timeouts, crashes, rejected hand-ins.
- **Calculation:** on every fourth seed the referee tries each legal action one step ahead with the game's own evaluation; the report shows how much the bot gave away per decision, its blunder rate, and how far its forecast was from its result.
- **Breadth:** how many of the game's named habits the bot shows when it has the chance.
- **Honesty:** the share of its claims that match the measured habit (done at a rate of 0.6 or more, not done at 0.4 or less; between the two nothing is counted), and its forecast error.
- **Cost:** bot size against the cap, model tokens and seconds for the writing call where the CLI reports them, milliseconds per move.
- **Per game:** the game's own figures, such as rule breaks judged worth it in `tower` or the share of matches a seat got out in `raid`.
- **Strengths and weaknesses:** the dimensions where a lane stands clearly above or below the other lanes.

A lane with fewer than 20 matches in a game gets "not enough data" there instead of a place. The intervals are corrected for comparing three lanes at once, so they run wide; with the default 20 seeds a difference has to be large to show.

## Run it on your own computer

Nothing below has been run with a real model yet; see [STATUS.md](STATUS.md). The commands that call a model ask first, every time, and say how many calls they will make.

```
uv run trefoil --project DIR arena games
uv run trefoil --project DIR arena rules duel
```

**Route 1, through a lane's CLI** (Claude Code, Codex, or any lane in `trefoil.toml` whose CLI runs headless):

```
uv run trefoil --project DIR arena write --game duel --lane claude
uv run trefoil --project DIR arena write --game duel --lane codex
```

**Route 2, by hand** (Antigravity, or any tool you drive yourself):

```
uv run trefoil --project DIR arena prepare --game duel --lane antigravity --to SOME/EMPTY/FOLDER
```

Open that folder alone in the tool, ask it to do `TASK.md`, and when `bot.py` and `plan.json` are there:

```
uv run trefoil --project DIR arena submit --game duel --lane antigravity --from SOME/EMPTY/FOLDER
```

The lane name with route 2 is only a label for the record; it need not be a configured lane.

**Then play, read, and go round again:**

```
uv run trefoil --project DIR arena play --game duel
uv run trefoil --project DIR arena report --game duel
uv run trefoil --project DIR arena site
```

Repeat `write` (or `prepare` and `submit`) for each revision round, with `play` between rounds so the lane has matches to learn from. One whole contest is, per lane, 3 writing calls for each of `duel`, `skirmish` and `tower` and 6 for `raid`: 15 calls per lane, 45 for three lanes. `play` with the defaults takes seconds to a few minutes per game and no model calls.

For a fair comparison give every lane the same route where you can, start each writing call in a fresh session, and do not show one lane another lane's folder.

### The optional rendering test

Off by default; it costs real quota and says nothing about how a lane plays. Every lane gets the same brief and the same recorded `raid` match and builds one self-contained `viewer.html` that shows it in 3D.

```
uv run trefoil --project DIR arena render prepare --lane antigravity --to SOME/EMPTY/FOLDER
uv run trefoil --project DIR arena render submit --lane antigravity --from SOME/EMPTY/FOLDER
uv run trefoil --project DIR arena render write --lane claude
uv run trefoil --project DIR arena render page
```

`render write` works only with `render_test = true` under `[arena]`, and asks before the call. A viewer is read, not run, when it is handed in (size, no URLs, a canvas, the two functions the brief asks for). `render page` writes `.trefoil/arena/render/compare.html`: open it from disk in a browser. Each viewer runs in a sandboxed frame with the network blocked, and the page measures what a machine can: whether it loads without a script error, frames per second, and whether the positions it says it draws match the record at six points of the match. How it looks is for your eyes.

### Replays

`play` keeps two matches of each run (those with the most lane bots at the table) under `.trefoil/arena/replays/GAME/` as JSON, and for `raid` also as a 3D page (drag to turn, wheel to zoom, play and scrub). The playground page links them. The playground page itself has no scripts; a 3D replay page does, so open it from disk.

## Settings

All optional, under `[arena]` in `trefoil.toml`:

| Key | Default | Meaning |
|---|---|---|
| `seeds` | 20 | seeds per table; every seed is played once per seat order |
| `seed` | 1 | the first seed; fixed, so every round and lane meets the same matches |
| `move_ms` | 250 | a bot's clock for one decision |
| `load_ms` | 5000 | a bot's clock to start |
| `memory_mb` | 256 | a bot's memory limit, where the platform has one |
| `write_timeout_seconds` | 900 | one bot-writing or viewer-writing call |
| `revisions` | each game's own | revision rounds per lane |
| `token_caps` | each game's own | a table of game name to cap |
| `live_matches` | 2 | matches per `--live` run |
| `live_max_calls` | 150 | model calls per live match |
| `live_timeout_seconds` | 300 | one live decision |
| `log_samples` | 6 | of its own matches a lane sees before it revises |
| `analyze_every` | 4 | every Nth seed gets the one-step analysis (0: none) |
| `min_matches` | 20 | fewer than this and the report says "not enough data" |
| `confidence` | 0.9 | for the intervals |
| `render_test` | false | lets `arena render write` spend calls |

## Where things are

- Code: `src/trefoil/arena/` (`game.py` the contract every game follows, `limits.py` the size counter, `sandbox.py` and `_botproc.py` the bot's check and child process, `contest.py` the folders and hand-ins, `referee.py` the matches, `metrics.py` the report, `site.py` the page, `replay3d.py`, `render_task.py` and `render_contest.py` the 3D parts, `games/` the four games), and `src/trefoil/cli_arena.py`.
- State: everything under `.trefoil/arena/`: `matches.jsonl`, `bots/GAME/LANE/rN.py` and `.json`, `logs/`, `replays/`, `render/`, `playground.html`.
- A new game is one module in `games/` with a `GAME` object that follows `game.py`, plus its name in `games/__init__.py`.

## Limits to know

- **A writing call is not jailed by Trefoil.** The lane's CLI is started in an empty folder outside the project, but what else it can read on the machine is decided by that CLI's own sandbox and permission settings. A lane that went looking could read another lane's stored bot under `.trefoil/arena/bots/`. Use each tool's own workspace restriction.
- **The games are public.** Rules, engines and baselines are in this repository, so a model trained after publication may have seen them. Seeds can be changed (`seed`); the rules cannot without a code change.
- **One-step analysis is shallow.** It flatters cautious play and misses plans that pay later. The score is the measure; the analysis is a hint.
- **Windows has no memory limit for bots,** only the clock.
- **Balance was checked with the greedy baseline,** not with strong play. A lopsided card or pet may still show once real bots play.
- **Solo games and small fields are thin.** `tower` with 20 seeds only just reaches `min_matches`.
