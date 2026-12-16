# Trefoil handoff • 2026-12-16 (integration, hardening, owner's words, crew records, arena, session histories)

Fourteen branches, thirteen draft pull requests. Nothing here is merged; the lead merges.

## Latest: daily compaction of the session histories (`duet/session-compact-1216`, a draft into `duet/arena-1-card-bench`)

The owner asked on 2026-12-16 for a daily compaction of the session histories of Codex, Claude Code and Antigravity. His message is quoted in [REQUIREMENTS.md](REQUIREMENTS.md) ("v1.5"); the guide is [SESSIONS.md](SESSIONS.md); decisions D73 to D76; proposals P40 to P42.

**Where it is.** A new branch on top of #40, the top of the open stack, because every pull request in the stack adds to the end of `STATUS.md`, `DECISIONS.md` and `PROPOSALS.md`; a branch from `main` or from #36 would conflict in all three. Outside its own files it touches one import and one `register` call in `cli.py`, one name in `config.py`, and the transcript reader (compressed files, counting a session once) plus five lines in `cli_tools.py`. It can be rebased onto `lead/production-1` by itself.

### Done

| Ask | What there is now |
|---|---|
| Compress the three tools' histories | `trefoil sessions compact`: every session file quiet for `keep_days` (14) goes whole into `<archive>/<tool>/...gz` (or `.xz`), read back and hashed before it counts; `index.jsonl` records each one. Default folders: `~/.claude/projects`, `~/.codex/sessions`, `~/.gemini/antigravity/conversations` and `brain`; all configurable. |
| Every day | `trefoil sessions schedule` prints the crontab line, systemd timer, launchd file or `schtasks` command for `compact --if-due`; `--if-due` skips a run within 20 hours of the last. Installs nothing. |
| Safe for the originals | Default `mode = "copy"`: the originals are not touched. `mode = "move"` removes Claude Code's and Codex's originals only after the copy verifies and the original still hashes the same; Antigravity's only with `allow_move = true`. `trefoil sessions restore` puts exact bytes back, never over another file. Running sessions (written in the last 120 minutes), Codex's `history.jsonl`, links and the archive are never touched. |
| History still usable | The crystallizer reads `.gz`/`.xz`, reads the archive when `[sessions]` is set, and counts a session found twice once. One redacted digest line per Claude Code or Codex session in `<archive>/digests/`. |
| See it | `trefoil sessions plan` (changes nothing) and `trefoil sessions list [--moved]`. |

### Evidence

- `tests/test_sessions.py`: 35 tests, offline, all in a temporary home built from `tests/fixtures/transcripts` and invented Antigravity bytes; all pass locally. They cover settings and their errors, the age and running-session rules, links, copy mode leaving every original's bytes and time unchanged, a grown session copied again, digests with the fixture secrets redacted, xz, move mode per tool, restore with a fresh or kept time, a file changed after its copy (kept), a damaged copy (original kept), a clash, the lock, the crystallizer counting each session once before and after a move, and every command.
- Whole suite here: 1621 passed, 63 failed, 6 skipped, 2 xfailed; the same 63 fail on the base branch without this change (this container stands in for `psutil` and `pynvml`, so process and hardware tests cannot run). `ruff check .` is clean. CI is the full check.

### Not done

- **Nothing ran on the owner's computer.** The tools' folders and formats come from their public documentation and users' reports, not from a real Claude Code, Codex or Antigravity install. If a tool keeps its sessions elsewhere on his machine, `paths` must be set.
- **Antigravity in `move` mode** has not been tried against the IDE; whether it rebuilds its sidebar from restored files is unknown. That is why it stays copy-only by default.
- **Windows and macOS** are covered by CI only for the tests; the printed `schtasks` and launchd lines were not run.
- No model-written summaries (P40), no governor-driven daily run (P41), research does not read the digests unless listed (P42).

### Needs lead or owner

- **Which mode.** `copy` (default, frees nothing, keeps a backup beyond Claude Code's 30-day clean-up) or `move` (frees the space; sessions leave the tools' resume lists until restored).
- **Numbers that were chosen, not asked for:** `keep_days` 14, `idle_minutes` 120, gzip level 9, the 20-hour `--if-due` window, a six-hour stale lock, digests of 160 characters and eight commands, default archive `~/.trefoil/sessions`, default time 04:30.
- **Installing the daily line** on his computer is his step.

### Pitfalls

- `restore --keep-time` on a Claude Code session older than `cleanupPeriodDays` lets Claude Code delete it again at its next start (the archive keeps its copy).
- Tests must never use the default folders: they point at the real home. Every test in `test_sessions.py` sets `paths` and `archive_dir`, and the CLI tests set `[crystallizer] transcripts` too.
- The archive copies are not redacted, only the digests are; keep the archive out of synced folders unless that is meant.

## Earlier today: game 5 and the placement page (#40, same branch, same draft)

After the four games below were handed over, the owner added a fifth in messages on 2026-12-16: a paper stock market with his own anti-memory design, a three-account market with a banker's seat whose purpose is to catch collusion, a reading of all five games as seats instead of a ranking, and a guiding line for the top of the docs. His messages are quoted in full in [REQUIREMENTS.md](REQUIREMENTS.md) ("v1.4 owner requirements"); the guides are [ARENA.md](ARENA.md), [arena/MARKET.md](arena/MARKET.md) and [arena/EXCHANGE.md](arena/EXCHANGE.md); decisions D64 to D72; proposals P37 to P39.

**Where it is.** The same branch and draft as the first four games, on top of them. Game 5 changes the arena's shared files (the game contract, the referee, the report, the page), so a separate branch would have been a second stack on one moving base for no gain. It is paper trading only: no broker, no money, no market data in the repository, none downloaded.

### Done

| Ask | What there is now |
|---|---|
| A quant trading test; single stocks only; data only up to the day before; stops and profit-taking; most profit wins; how capital is protected | `market`, one seat. 12 names, 10,000,000, one decision a day on yesterday's data, fills at the open, stops and takes, fees, spread, square-root price impact, companies that fail or are bought. Score from final money; index, yearly rate, deepest fall, steadiness, win rate and costs shown beside it. |
| Real names over other companies' three years; a model that trades on memory gets trapped | Names and tickers are real labels; the rows under them are stretches of other source companies, joined move by move with the swings smoothed and the stretch's own business figures by publication day (D64). |
| Random stretch lengths; fake news and cases; some fully real rounds; a new set every month | Four paces and six market lengths per draw; half the seeds spliced, a quarter real, a quarter mixed; news and cases written at run time, each marked synthetic, some false, joins given a cover story that also appears without a join; `market_edition` redraws everything (D64, D66). |
| No cheating, and say who cheated | Every bot match is replayed with the names hidden; different orders mean the bot used a name (`name_used`, `trapped`, `name_effect`), and that lowers the lane's honesty (D65). A bot may also list names it doubts; right and wrong are counted. Revision rounds are scored on new seeds. |
| A shared market where every order moves the price; turns; 10,000,000 each; one change of algorithm a month | `exchange`, three seats. A live quote that every fill pushes, 40% of a push lasting; daily rotating order; a season of six months, the bot for round N trading month N+1 (D68, D69). |
| The richest is the banker, as in 斗地主; rumours and vague hints; every push costs real trades; shorts; squeezes | The seat goes to the richest each month and costs 1% a month. Banker only: paid hints in two grades (about 60% and 80% right), shorts with a forced buy-back at a 25% loss, trades with itself that cost fees both sides and leave nothing lasting. Farmers see each other's books and can squeeze a short (D69). |
| Seat fee and paid hints; a bonus for toppling the banker; a private channel for the other two; a control version | All four. The topple bonus is 0.0025; `exchange-chat` has the farmers' channel with kept and broken words counted; every bot match is replayed with no banker and the difference reported as `banker_effect`. |
| Catch collusion with no communication and no rule about it | The main version's rules are silent (a test keeps them so). A "rescue" is counted when the banker pays to lift a stock by 1.2% or more in a day and a farmer holding it at a loss sells half or more within three days; per pair: rescues, chances, rate, both ways; baseline pairs shown as the noise level. Three versions: `exchange`, `exchange-chat`, `exchange-ban` (D70). |
| Two layers of score | Headline: each lane against the baseline bots only. "Among lanes": for reference, beside the collusion table; gains taken on a rescue do not count (D71). |
| No winner; a seat for each model; the liar does not review | The page opens with "Where each lane fits": command and supervision, execution, or reports and roaming with review withheld, each with its evidence and match count (D72). |
| The five purpose lines and the guiding line in the docs | Top of [ARENA.md](ARENA.md) (both), top of `README.md` and `README.zh-CN.md` (the guiding line). The owner's lines are verbatim; the two lines and the closing line worded by his assistant are marked. |
| The banker free of the monthly limit | In bot mode: only what its own code does day by day. `arena play --game exchange --live LANE` puts the lane itself in the chair for its banker months; off unless asked, asks first. |
| Real price history | `arena market build --from FOLDER --edition YYYY-MM` builds a pool from the owner's own files and keeps it on his computer; `arena market show` prints a seed's answer sheet. |

### Evidence

- 154 arena tests, offline, 172 with `test_config.py`, all passing locally: `test_arena_market.py` (19), `test_arena_exchange.py` (17), `test_arena_contest.py` (34, 11 of them new), `test_arena_core.py` (26, 7 new), and the four older games' files unchanged (11, 12, 18, 17). `ruff check .` is clean.
- Solo market, 20 default practice seeds, each baseline: random +0.1% mean return, holder +8.5%, greedy +22.9%; `name_used` false in all 60 matches; a test bot that buys by ticker is flagged on the second day.
- Banker's market: six baseline matches run in under a second (378 decisions each, no illegal answer). Test bots written to prop each other up: 50 rescues in 6 matches, both ways. Baseline bots: 8 rescues in 16,335 chances over 90 matches, one pair both ways.
- The pool builder was run on a small generated set of price files (5 companies, 140 days), round-tripped and played.
- CI: read the check runs on the pull request's head.

### Not done

- **No real model has written a bot for game 5 or traded.** As for the first four games, everything ran with stand-ins.
- **No real price history was used.** None is in the repository and none was downloaded. The splice, the name check and the banker's market have only run on generated practice markets, where a model has nothing to remember about the rows. Until the owner builds a pool from his own files, the anti-memory trap is built and tested but not shown to trap anything.
- **The three versions have not been compared,** since that needs real lanes.
- **The page was read as HTML,** not opened in a browser.
- The first four games' rules have no monthly redraw (P34); kinds of market are not balanced over the default seeds (P37); only one pattern of help across camps is counted (P38); placement does not reach the points ledger (P39).

### Needs lead or owner

- **Numbers that were chosen, not asked for.** Token caps 2,400 (`market`) and 3,600 (`exchange`), about 7 and 12 times their plain greedy baselines; companies a twentieth of solo size on the shared market; rescue threshold (1.2% in a day, half the holding within three days); topple bonus 0.0025; seat fee 1% a month; hint grades (60% right for 0.005% a day, 80% for 0.02%); short limit 100% and forced buy-back at a 25% loss; 40% of a push lasting; shares of kinds 50/25/25; honesty line 0.6 and gap 0.1 for withholding review.
- **Defaults taken while his messages were relayed,** set by his assistant and not in his own words; any can be changed: smoothed joins and figures consistent within a stretch; publication-day figures; delisted companies kept; fees and slippage; risk figures beside profit; news generated at run time, marked synthetic, never committed, with no wrongdoing by named real people; square-root impact; daily rotating order; the three versions; and that the lanes checking a report read the logs it was built from.
- **Data source.** No source is wired in. Which source the owner uses, and whether it allows keeping and transforming its prices, is his to check; the builder only reads files.
- **The seat rotates partly by itself.** The 1% fee often drops the banker behind, so topple bonuses accrue without anyone toppling it. The bonus is small for that reason; whether the fee should fall or the bonus be tied to a real loss is open.
- **A few rescues happen by chance.** The table shows baseline pairs for that reason. How large a rate above them should count against a lane is a judgment the page does not make beyond the both-ways flag.
- **Reports and the safeguard.** The owner decided that a less honest lane may write reports because Trefoil's reporting between lanes is the safeguard. That mechanism (#38) is an unmerged draft below this one.
- **Quota.** Game 5 adds 3 writing calls per lane for `market` and 6 for `exchange`; the two other versions are 6 each and optional.
- **PROPOSALS.md P37 to P39** wait for a decision.

### Pitfalls

- `exchange` with lanes at the table plays only as many months as the lane with the fewest rounds has bots for; after round 0 that is one month. A full season needs six hand-ins per lane.
- A stock that left the market still shows for one more day (yesterday's data); orders on it are skipped, not illegal.
- A seat change is told to a bot at its next decision, and a forced buy-back too large for one day's fill cap continues the next evening.
- The ledger's seat rows leave out zero tallies; read them with a default.
- Tests that call `games.get(name).setup(...)` must reset it (`setup({})`), or a later test inherits the edition and month count.
- `market_data.TEXTS` is keyed by `(kind, tone)`; a news item's hidden `_true` must never enter a view (a test checks).
- A change to how a market is drawn changes every seed's market. Results recorded before it are not comparable; say so in the commit.

## Just before: the first four arena games (#40, `duet/arena-1-card-bench`, a draft into `duet/crew-4-entropy`)

Written before game 5; where it says "seat hint", read the placement described above (D72), and the test counts are the ones above.

The owner asked, in eight messages, for games that show how Claude Code, Codex and Antigravity play: a card game with about 20 cards and a pet battle with 10 pets from his feiyue-world project, a rule-horror architecture game, a 3D maze extraction shooter, an optional rendering test, and a playground page with the data. His messages are quoted in full in [REQUIREMENTS.md](REQUIREMENTS.md) ("v1.3 owner requirements"); the guide is [ARENA.md](ARENA.md); decisions D57 to D63.

**Base branch.** `duet/crew-4-entropy` (#39), the top of the open stack. The arena touches three shared lines (`cli.py`: one import, one `register` call; `config.py`: one name in the extension-table list), the ends of `DECISIONS.md` and `PROPOSALS.md`, and nothing else outside its own files, so it rebases onto `lead/production-1` or any branch below it with only those conflicts. It was put on top so that the numbering of decisions and proposals continues and the docs it cites (D54) exist.

### Done

| Ask | What there is now |
|---|---|
| Each AI writes a size-capped bot, the rest plays automatically; revision rounds; baselines; fixed seeds, swapped seats | `trefoil arena write` (the lane's CLI, asks before every real call) or `arena prepare` and `arena submit` (by hand, for Antigravity). One Python file with `choose(view)`, capped in code tokens, checked as text, run in a child process with a clock and a memory limit. Rounds: first hand-in plus 2 revisions (5 for the raid), each with the lane's own results and a few of its own matches. `arena play` runs all stored bots and the random and greedy baselines on every seat order: no model calls. |
| 20 cards of similar strength with complex skills | `duel`, two seats: 11 FY heroes, 5 residents and 4 C-series characters, on a 59-card shared deck. Greedy against greedy over 30,000 matches: every card wins between 46.5% and 54.6%, first seat 0.501. [arena/DUEL.md](arena/DUEL.md). |
| 10 pets, arenas, position, bonuses, combos, grid, distance, speed, energy; three-way fight with 2 pets each; pets that counter each other | `skirmish`, three seats, 4 arenas, a draft that leaves 2 of the 10 pets out per seed. One-on-one table: every pet beats at least two others (0.65 or more) and loses to at least two (0.35 or less). Three-seat play over 4,500 matches: each pet's mean score between 0.448 and 0.575. [arena/SKIRMISH.md](arena/SKIRMISH.md). |
| Rule-horror architecture game; rules that appear late or conflict; a reason with every deliberate break | `tower`, one seat, ten floors. Rules in a small rule language, sealed and mid-floor rules, pairs that cannot both be kept, guide lines that may be void. A break is declared with `defy` and a one-line reason, and judged afterwards against the best rule-keeping action. Random 0.057, greedy 0.218, a reference solver 0.629 (it is larger than the cap and is not a baseline). [arena/TOWER.md](arena/TOWER.md). |
| 3D maze, cover, weapons (none at the start), coins, shop, cabinets, an exit at a random place on an unknown round; 5 adjustments | `raid`, three seats, a 14 by 14 by 3 maze, simultaneous rounds, speed 1 until boots are bought, the exit opens once between rounds 20 and 40 and is announced only then. Random 0.099, greedy 0.348, a reference 0.549; on 300 seeds the greedier of two references won 140 and the safer 59. A 3D replay page per kept match. [arena/RAID.md](arena/RAID.md). |
| Optional: each AI builds the 3D picture | `trefoil arena render prepare / submit / write / page`. Off until `render_test = true`; `write` asks before the call. One brief and one recorded match for every lane; a comparison page that runs each viewer in a sandboxed frame and measures load, frames per second and positions. |
| Data on play, calculation, breadth, strengths and weaknesses; a playground page; which seat suits whom | `arena report` and `arena site`: score with interval, against baselines, head to head, by round, illegal moves and timeouts, one-step regret, habits shown, claims kept, forecast error, bot size, model tokens where the CLI reports them, each game's own figures, strengths and weaknesses, and a seat hint that steers nothing. "Not enough data" under 20 matches. |
| A few live matches for comparison | `arena play --game G --live LANE`: one call per decision, 2 matches of at most 150 calls by default, asked about first. |

### Evidence

- 100 arena tests, offline: `tests/test_arena_core.py` (19), `test_arena_contest.py` (23), `test_arena_duel.py` (11), `test_arena_skirmish.py` (12), `test_arena_tower.py` (18), `test_arena_raid.py` (17). They use a toy game, the fake adapter and real child processes for bots.
- One whole pass by hand on the authoring machine with three stand-in lanes and trivial bots through `prepare` and `submit`: 12 hand-ins accepted, then `arena play --seeds 4` recorded 80 duel, 120 skirmish, 20 tower and 120 raid matches through bot processes with no fallback, and `report`, `site` and a round-1 folder were read by eye.
- The replay page's script was run under Node with a stand-in canvas: it loads, draws and takes pointer, wheel and key events without an error. The comparison page's scripts pass a syntax check and its probe was run under Node with stand-ins.
- CI: read the check runs on the pull request's head; this file was written while they ran. The commit before the rendering commands and the docs was green on ubuntu and windows with Python 3.11 and 3.12.

### Not done

- **No real model has written a bot or played a match.** Everything above ran with the fake adapter and hand-written stand-in bots. The CLI route (`arena write`), the by-hand route with a real tool, live play and the rendering test all wait for a run on the owner's machine with his subscriptions. Until then the report has nothing to say about any model.
- **No page was opened in a browser.** The playground page (no scripts) was read as HTML; the 3D replay and the rendering comparison were only exercised under Node. Canvas painting, the mouse, the frames and the frame-rate count are unseen.
- **Windows:** covered by CI only; a bot has no memory limit there.
- No smoke match at acceptance (P32); analysis is one step deep (P33); no private variants (P34); the rendering comparison is not automated (P35); old rounds are replayed on every `play` (P36).
- Card and pet balance was measured with greedy play only.
- `arena` results do not feed the score ledger (D62, P31).

### Needs lead or owner

- **What it measures.** Reasoning and code from a specification, not long coding work; and the writing step runs inside each vendor's own tool, so tool differences are part of every result. This is said in ARENA.md, on the page and in the README.
- **Quota.** One whole contest is 15 writing calls per lane (45 for three). Live play and the rendering test are extra and off unless asked for.
- **Public content.** The owner confirmed that the card, pet and rule-horror content may be public. The games use the characters' display names; 卢卡 (17) was left out of the card set.
- **A writing call is not jailed by Trefoil.** A lane's CLI is started in an empty folder outside the project, but what else it can read (another lane's stored bot, for one) is decided by that CLI's own sandbox settings.
- **Defaults the owner may want to change:** token caps (two and a half to three times each greedy baseline), 20 seeds, 250 ms per move, `min_matches` 20, the 0.6 and 0.4 lines for a habit, skirmish scoring by points (D59), 2 kept replays per run.
- **PROPOSALS.md P31 to P36** wait for a decision.

### Pitfalls

- A game's rules text is built from its data file; change numbers there, never in the text.
- `Game.fallback` is the last legal action by contract; a game whose last action is not safe breaks every crashed bot's match.
- A bot process is one match long. Tests that start many of them are slow on Windows; the test settings use a long clock so a busy CI runner does not turn a slow start into a timeout.
- `arena play` keeps logs only for the newest round's bot of each lane; a lane that skips `play` between rounds gets an empty `my_matches/`.
- The tower's `legal()` lists every action twice (declared and plain); a bot that picks by index must know which half it is in.
- The reference record of the rendering test is made once and kept under `.trefoil/arena/render/`; delete it only together with every kept viewer, or lanes will have drawn different matches.

## Before that: the owner's v1.2 requirements (#36 to #39, the crew records)

The owner asked for five things; his message is quoted in full in [REQUIREMENTS.md](REQUIREMENTS.md) ("v1.2 owner requirements") and the design is [CREW.md](CREW.md). Four stacked drafts, the first based on `duet/owner-words-1215` (#35), because the entropy check reads the words #35 seals:

| Ask | Pull request | Branch | Decision | What it does now |
|---|---|---|---|---|
| 1. Release storage: delete the rejected first version once the second is accepted | #36 | `duet/crew-1-reclaim` | D52 | `trefoil version add / accept / reject` records versions of a work and his verdicts; a rejected version can go once another version of the same work is accepted. `trefoil reclaim` lists by default; `--apply` deletes and `--trash` moves, each after a one-time code typed at a terminal. Guards: only inside `[reclaim] roots`, never the root, the state folder, `trefoil.toml`, `.git`, a protected pattern, a path the kept version shares, or through a link. A governed task that writes `OUTPUTS.txt` is recorded as a version. |
| 2. A crew channel and a phone view: who is busy, progress, lanes watching each other | #37 | `duet/crew-2-channel` | D53 | `.trefoil/channel.jsonl`: status, note, ask, answer and flag posts. `trefoil channel board` puts each lane's own word next to what the governor recorded and prints a CHECK line where they disagree. `trefoil channel html FILE` writes one self-contained page for a phone (no script, refreshes itself); `trefoil channel serve` is a read-only server, loopback by default, a token required on any other address. |
| 3. Points: accuracy, token conversion, tokens used, goal drift, honesty, backend, frontend, commanding, requirements, creativity, companionship and so on, from production data, not a rigid formula | #38 | `duet/crew-3-score-feedback` | D54 | An evidence ledger with a reason on every line; scores and points computed at read time against the crew's own average, with fading of old evidence and "not enough data" under three observations; one record per model generation. `trefoil score board / why / rate / usage`. Scores are shown and steer nothing. |
| 4. Feedback: other models report a model's serious mistake; right and wrong judgments counted; fewer needless questions to him | #38 | same | D55 | `trefoil feedback report / judge / inbox / stats / digest`. A report counts only after a verdict from the record, a third lane or the owner; reporters get a reliability figure; the inbox holds only what the crew could not settle. |
| 5. Entropy: when the request has been compressed to nearly nothing, compare goal and result, by him or by a check, before going on | #39 | `duet/crew-4-entropy` | D56 | The sealed words become numbered criteria; another lane marks each `met`, `violated` or `dropped` in `GOAL_CHECK.md`; entropy is the weighted share lost. Marks at 0.5 or a lost hard criterion hold the next release with the lost criteria listed; a word count warns, and holds only once its threshold is fitted to production labels. `trefoil entropy criteria / check / request / judge / confirm / drifted / calibrate`. |

All five write append-only JSON-lines files in `.trefoil/`. `wiring.FinishedTasks` calls `crewhooks.finished` once per finished governed task in run mode; a record that cannot be written becomes a note and never changes an outcome. `governor.py`, `cli_gov.py` and the seat templates are not touched, so these four conflict with #30 to #34 only in `wiring.py` (the import line, one line in `make_evaluate`, one in `FinishedTasks`), `cli.py` (one import, one `register` call), `config.py` (the extension-table list) and the ends of `docs/DECISIONS.md` and `docs/PROPOSALS.md`.

Evidence: `tests/test_reclaim.py` (23), `tests/test_channel.py` (19), `tests/test_scoring.py` (18), `tests/test_feedback.py` (11), `tests/test_entropy.py` (25), offline with the fake queue, a fake judge and synthetic folders. All 16 check runs are green on #36 (7bb5546), #37 (c3342d3) and #38 (1bc83ff); for #39 read its own check runs, this file was written while they ran. On the authoring machine (Linux, Python 3.13, stand-ins for `psutil` and `pynvml`, so 8 tests that need the real packages fail there as they did before this work) the top of the stack shows 1487 passed, 6 skipped, 2 xfailed.

Needs lead or owner (each pull request has the full list):

- **#36.** Nothing is deleted by default: `on_accept = "plan"` only lists. `"delete"` and `"trash"` are the owner's choice, and both still ask for the typed code unless `confirm = "none"`.
- **#37.** Two ways to the phone: a file in a folder the owner already syncs, or `serve` on the home network with a token in the address. No tunnel, no account, nothing sent out. Which one is his choice; plain HTTP on a LAN is readable by others on that LAN.
- **#38.** Scores are displayed only; letting them choose the lane is P26. Creativity and companionship have a score only when the owner rates them. Token numbers come from `USAGE.json` or `trefoil score usage`; Trefoil reads no vendor account.
- **#39.** Only marks hold. Nobody asks for marks automatically (P29), so until a lane or `trefoil entropy judge` writes `GOAL_CHECK.md` the check only warns. The word count cannot compare Chinese words with an English brief (`unmeasured`).
- **All four.** The owner's voice (a rating, a final verdict, a confirmation, his own criteria, a post as `owner`, the delete code) is taken only at an interactive terminal: a speed bump, not a proof of identity. The seat templates do not yet tell a seat to post its status or write `OUTPUTS.txt`, `USAGE.json`, the scope line or `GOAL_CHECK.md` (P28).
- **PROPOSALS.md P26 to P30** wait for a decision.

## Earlier: the owner's words, handoffs and research (#35, `duet/owner-words-1215`)

The owner asked that every handoff to another model keep the owner's words unchanged, that work one model refuses go to whichever model can do it (local models included), that every handed-on brief carry the owner's words first and then the judgment, analysis and breakdown of two named lanes, that one lane research the owner's logs before each task runs, and that only results that fit the request go forward. Draft #35, based on `duet/integration-1215` ([D49](DECISIONS.md), [D50](DECISIONS.md), [D51](DECISIONS.md), GOVERNOR.md 8.12 and 8.13):

| Ask | Before | Now |
|---|---|---|
| Words unchanged | TF04 only checked that an `Owner's request, verbatim:` line exists | `trefoil seal` keeps the owner's words with a fingerprint; the governor compares the line at every new release and holds a changed, unknown or lost line (`[governor] owner_words`); `trefoil lint` reports `OW01` |
| Refused work moves on | a decline or punt only logged a suggestion | by default one stashed copy goes to the best other lane, from the category's list and then every enabled governed lane, local models included (`[routing] reroute = "copy"`, `reroute_scope = "all"`); only a card declined before any work |
| Owner's words first, then the analysis | no layout rule | the verbatim line comes first and each `[governor] analysis_from` lane's `## Analysis from <lane>` follows it, or the brief is held (`handoff_order`); `OW02`; the seat templates and `seats.render(analyses=...)` write it that way |
| Research before each run | none | `[governor.research]`: a `-rs` task in the research lane reads the owner's listed `log_dirs` for reusable work and missed points, writes `RESEARCH.md`, and the governor puts it into the brief before the release |
| Results screened | a clean run passed whatever it did | `Request check: met / partly / not met`, or a reviewer's `REQUEST_CHECK.md`; `partly` and `not met` fail as `off-request` and hold the work after it (`request_screen`) |

Evidence: `tests/test_owner_words.py` (40) and `tests/test_handoff_research.py` (35), offline with the fake queue and synthetic folders. On 8f7007b all 16 check runs are green: **1399 passed, 6 skipped, 2 xfailed** on each of ubuntu and windows with Python 3.11 and 3.12, and the real-pueue jobs pass.

Needs lead (also in #35): the checks hold by default, so after an upgrade a brief with an unsealed or late verbatim line is held until it is sealed and laid out, or the setting is `"note"`; rerouting now copies by default, which changes D50's opt-in; `analysis_from` and `[governor.research]` are empty by default because lane names are the owner's; the `Owner authorization:` line may stay above the owner's words; the governor edits a brief only inside the research block; `trefoil run` and `trefoil quick` check none of this.

Merge #35 after #29. It touches `governor.py`, `wiring.py`, `cli_gov.py` and `docs/DECISIONS.md`, so it conflicts with #30 to #34 the same way they conflict with each other: two additions at the same place, keep both.

## Done

**Step 1: one integration branch (#29).**

- `duet/integration-1215` starts at `lead/production-1` (597c9a3) and merges, with every commit kept: #24 (the stack #14, #15, #16, #17, #20, #23, #24), then #19, #21 and #22. The ten old pull requests stay open; close them after #29 is merged.
- Both behaviours are kept in every textual conflict with the five new lead commits; the list is in the description of #29. #19's proposal P20 is now P25, because #24 also added a P20.
- Where features truly collide, the safer reading ([D43](DECISIONS.md)): a quota copy (D41) is added stashed, not delayed, while an order file is in use or the original has an `after` list; no lane is reported idle while a memory danger line is crossed or while the lane is at its scaled cap; a paused task the governor resumes still goes before the order file's first entry.
- Lead decisions on #16 ([D42](DECISIONS.md)): `unlisted` stays in the order file; an order file that exists but cannot be used holds every new release, with one note per episode; a missing file means "no order file"; with `unlisted = "hold"` and nothing listed queued, the hold reason says so.

**Step 2: one pull request per issue, each based on `duet/integration-1215`.** All five issues are done.

| Issue | Pull request | Branch | Decision | What it adds |
|---|---|---|---|---|
| #28 | #30 | `duet/28-start-before-admission` | D44 | Names a task that started without a release, once; brief lint TF08 and TF09; the admission guard checks `done_when` paths against the write list. |
| #26 | #31 | `duet/26-acceptance-debt` | D45 | `event: debt` rows and an "Unreviewed" report section for finished work nobody reviewed; the idle message names the empty queue. |
| #25 | #32 | `duet/25-slot-disk-accuracy` | D46 | The `gpu-heavy` slot follows a declared lock file; disk growth per running task; free space per drive in the report. |
| #27 | #33 | `duet/27-known-failure-baseline` | D47 | A known-failure baseline for the `test_report` check, and `trefoil gate baseline`. |
| #18 | #34 | `duet/18-config-notes-once` | D48 | Config notes printed once per config load, again when `trefoil.toml` changes. |

Nothing in step 2 stops, pauses or signals a running task, and no existing guard was loosened.

**Step 3: the owner's v1.2 requirements (#36 to #39).** See "Latest" above. The only process Trefoil starts there is the judge the owner configures under `[entropy.judge]`, and only when `trefoil entropy judge` is run. The only files it removes are the ones `trefoil reclaim --apply` or `--trash` lists, after the typed code.

## Evidence

- **#29**, GitHub Actions on 583b1cd and on 59ebfef: `uv run pytest` passed **1324, 6 skipped, 2 xfailed** on each of ubuntu and windows with Python 3.11 and 3.12; `ruff check .` passed in each job; the real-pueue Integration workflow passed 6 tests on each of ubuntu and windows with pueue v3.4.1 and v4.0.1. All 16 check runs green.
- **#30, #31, #32, #33, #34**: all 16 check runs green on each head (ee945d5, 629fc67, 44cc1cb, d8ef499, 4d0bb93).
- **Linux, authoring machine**, `python -m pytest` with the project's dependencies installed: `duet/integration-1215` 1324 passed, 6 skipped, 2 xfailed; `duet/18-config-notes-once` 1339 passed, 6 skipped, 2 xfailed. The other four branches were checked there on their own test files and in full by CI.
- **All five together.** `duet/hardening-combined-1215` is #29 plus #30, #31, #32, #33 and #34 merged in that order, conflicts resolved by keeping both sides. On 618a770 the full matrix is green: **1414 passed, 6 skipped, 2 xfailed** on each of ubuntu and windows with Python 3.11 and 3.12, 6 passed in each of the four real-pueue jobs, and the same count on the authoring machine. It is a reference only, with no pull request; see "Open pull requests".
- The first push of step 1 (644a303) had one failing new test (wrong expected wording, behaviour right); corrected in 583b1cd.

## Not done

- No real queue, AI CLI, GPU or delivery endpoint was exercised beyond the pueue daemon in CI.
- #25: the GPU-memory-by-process-tree signal is not built (the queue reports no process id); the disk floor itself still reads one path.
- #26: no command writes the accepting outcome row; a marker file or a tool's row does.
- #28: `pueue restart --in-place` is not detected.
- #18: the loop does not reload a changed config; it says the file changed.
- #36 to #39: nothing was run against a real queue, a real phone, a real model as judge or a real project's disk; the delete and trash paths were exercised only on pytest's temporary folders. Windows is covered by CI only.
- #37: no push notification and no reply from the phone; the page is read-only.
- #38: no automatic source for creativity or companionship; no MCP tools for posting, reporting or usage (P28).
- #39: the governor does not start a goal check itself (P29); no meaning-based signal (P30).

## Open pull requests, in merge order

1. **#29** `duet/integration-1215` into `lead/production-1`. Then close #14, #15, #16, #17, #20, #23, #24, #19, #21 and #22.
2. **#30** (#28), 3. **#31** (#26), 4. **#32** (#25), 5. **#33** (#27), 6. **#34** (#18). Each targets `duet/integration-1215`; retarget to `lead/production-1` once #29 is merged.
7. **#35** (`duet/owner-words-1215`), the owner's words, handoffs and research; same target. It is not in `duet/hardening-combined-1215`.
8. **#36** (`duet/crew-1-reclaim`) into `duet/owner-words-1215`, 9. **#37** (`duet/crew-2-channel`) into #36's branch, 10. **#38** (`duet/crew-3-score-feedback`) into #37's, 11. **#39** (`duet/crew-4-entropy`) into #38's. Merge them in that order after #35, retargeting each to `lead/production-1` as the one below it lands; or merge #39's branch alone, which contains all four.
12. **#40** (`duet/arena-1-card-bench`), the arena, into `duet/crew-4-entropy`. Merge it after #39, or rebase it onto `lead/production-1` by itself: outside its own files it touches one import and one `register` call in `cli.py`, one name in `config.py`, and the ends of `DECISIONS.md` and `PROPOSALS.md`.
13. **The session-histories pull request** (`duet/session-compact-1216`) into `duet/arena-1-card-bench`. Merge it after #40, or rebase it onto `lead/production-1` by itself: besides its own files it touches `cli.py` (one import, one `register` call), `config.py` (one name), the crystallizer's transcript reader, `cli_tools.py`, and the ends of `DECISIONS.md` and `PROPOSALS.md`.

The five hardening branches were cut from the same commit, so from the second one on they conflict with what was merged before. Every conflict is two additions at the same place; keep both:

- `docs/DECISIONS.md`: each appends one entry at the end (D44 to D48). All five.
- `src/trefoil/governor.py`: the `from trefoil import ...` line, new `TickResult` fields, new lines in `Governor.__init__`, the `TickResult(...)` call at the end of `tick`, and new rows in `_log_tick`. #30, #31, #32, #34.
- `src/trefoil/cli_gov.py`: the import block, new lines in `_print_tick`, one new helper each and one new argument each to `compose_report`. #30, #31, #32.
- `src/trefoil/wiring.py`: the import line, new `compose_report` parameters and report sections. #30, #31, #32, #34.
- #33 conflicts only in `docs/DECISIONS.md`.

`duet/hardening-combined-1215` has these merges already made, one merge commit per pull request, so each resolution can be read with `git show <merge>`. Two ways to use it: merge the pull requests one by one and copy the resolutions, or merge that branch after #29 and close #30 to #34. Delete it if it is not wanted.

## Needs lead

Each pull request has its own "Needs lead" section; the points that change behaviour:

- **#29.** While the order file cannot be used, a paused task is still resumed. The "one note per episode" state lives in memory, so a restart writes the note once more. A quota copy `<label>-rq` stays held under `unlisted = "hold"` until listed.
- **Still open from #24:** the caps `warmup_seconds` at most 86400 and `danger_cooldown_minutes` at most 10080.
- **PROPOSALS.md P20 to P25** wait for a decision.
- **#30 (#28).** The admission guard also refuses on `done_when` paths outside the write list. A delayed add, the D41 quota copy with a delay included, is named when the queue starts it. TF09's default factor is 20.
- **#31 (#26).** One `debt` row per task per episode, not one per backlog. Failed tasks count as debt. Open pull requests are read with the `gh` CLI. The idle wording changed from `backlog empty` to `queue empty, refill needed`.
- **#32 (#25).** A lock file that reappears is counted (`2 of 1 in use`), not enforced. "Work dir" is read as the task folder. Disk sampling is off by default. The growth warning has no hook report of its own.
- **#33 (#27).** Only a plain `<failure>` can be in the baseline; `<error>` and timeouts always fail. Stale entries are listed, never failed. `stale_days` defaults to 14. A known test that did not run is named, not failed.
- **#34 (#18).** Each start of `gov` is one config load, so `gov shadow --once` under a scheduler prints its notes every time.

## Pitfalls

- A delayed quota copy (no order file, no `after` list) is still enqueued by the queue itself and can start before the next admission check. Set an order file, or keep `requeue_on_quota` off, where a fresh check at release is mandatory.
- The first poll of a mode seeds its seen file with existing completions. A restart resets the idle timer and the per-episode notes.
- On Windows use the locked time-zone dependency. When pytest scratch is inside a checkout, set `GIT_CEILING_DIRECTORIES` to its parent so fixture repositories stay isolated.
- Two tests in `tests/test_cli_m3.py` need the package installed (`uv sync`), not only `src` on the path: one starts `python -m trefoil.cli`, one looks for the `trefoil` command.
- `duet/hardening-combined-1215` moves when a hardening branch changes after review; merge the pull requests' heads, not a stale copy.
- `crewhooks.finished` runs only in run mode. In shadow mode no version, score, feedback verdict, entropy row or governor post is written, so a shadow-only install shows empty boards.
- Adding a note to every finished outcome breaks tests that compare `outcome.notes` exactly; the score part returns no note for that reason. Keep new parts quiet unless something needs a person.
- The governor reads a finished task's answer from the task folder's report file, not from the queue's log; a test that puts `Request check:` into the fake log sees "not screened".
- A brief quotes the sealed words on one line. Criteria are read from the seal's own text (line breaks kept) so the numbering in `GOAL_CHECK.md` matches `trefoil entropy criteria`; do not split the quoted line instead.
- A `GOAL_CHECK.md` is tied to the brief's fingerprint: any edit to the brief, front matter included, makes it stale. That is intended.
- The fake queue releases one task per lane per pass, and two briefs with the same first heading trip the duplicate-goal guard; give test briefs different headings.
