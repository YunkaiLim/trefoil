# The crew records: storage, channel, scores, feedback, entropy, the look

Design for the owner's v1.2 requirements ([REQUIREMENTS.md](REQUIREMENTS.md), "v1.2 owner requirements"). The owner's words are quoted there; this page says how each one is built. Everything here keeps to the rules of governor mode: Trefoil never stops, pauses or kills a process it did not start, reads no vendor token, and sends nothing anywhere.

All five records are append-only JSON-lines files in the state directory (`.trefoil/`), one object per line, like `governor.jsonl`. A line that cannot be read is skipped and counted, never repaired. `wiring.FinishedTasks` calls `crewhooks.finished` once for each finished governed task (run mode only); a record that cannot be written becomes a note on the outcome and never changes the outcome.

## 1. Releasing storage

**What the owner asked.** When the first version is rejected and the second one satisfies him, the first can be deleted so it stops taking space. That is his example; the rule built from it is general.

**The rule.** A *work* is anything tried more than once: a card, a task folder, an asset. Each try is a *version* with the paths it produced. The owner gives each version a verdict. A version is **reclaimable** when it is `rejected` and another version of the same work is `accepted`. A version with no verdict is never touched, whatever its age, and neither is the accepted one.

**Records.** `.trefoil/versions.jsonl` holds three events: `version` (work, number, paths, lane, model, task), `verdict` (accepted or rejected, by whom, why; a later verdict replaces the earlier) and `reclaimed` (what was removed, how many bytes, what failed).

**How versions get there.**

- By hand or from a script: `trefoil version add WORK PATH... [--lane L --model M --task T --note N]`. Every path must exist.
- From governor mode: a run that writes `OUTPUTS.txt` in its task folder (one produced path per line, relative to the folder or absolute, `#` for comments) is recorded as the next version of its work when it finishes. The work's name is the card's `work`, else its `id`, else the task folder. An `OUTPUTS.txt` older than the task's start is ignored.

**Commands.**

| Command | What it does |
| --- | --- |
| `trefoil version list [WORK] [--json]` | versions, verdicts, which are reclaimable |
| `trefoil version accept WORK [N] [--why ...]` | the owner is satisfied with version N (default: the latest) |
| `trefoil version reject WORK [N] [--why ...]` | the owner rejects it |
| `trefoil reclaim [--work WORK] [--json]` | lists what can go and how much space it holds; removes nothing |
| `trefoil reclaim --apply` | deletes the listed paths for good, after the confirmation |
| `trefoil reclaim --trash` | moves them under `trash_dir` instead; the space is freed by `--purge` |
| `trefoil reclaim --purge` | deletes trash batches older than `trash_days` |

**Settings.**

```toml
[reclaim]
on_accept = "plan"      # plan (list only) | delete | trash | off: what `version accept` goes on to do
confirm = "terminal"    # terminal (a one-time code typed by the owner) | none
roots = ["."]           # only paths under these folders can ever be removed
protect = ["*.psd"]     # glob patterns never removed
trash_dir = ""          # default: .trefoil/trash
trash_days = 7
```

**What guards a removal.** Deleting is the one thing in Trefoil that cannot be undone, so every guard defaults to the safe side.

1. Nothing is removed by default. `version accept` and `reclaim` list; removal needs `--apply`, `--trash` or the owner's `on_accept` setting.
2. Removal waits for a one-time code typed at an interactive terminal (the pattern of `power full`, D40). An agent's shell or a script cannot pass it. `confirm = "none"` is the owner's opt-in to unattended removal.
3. Only paths recorded for a reclaimable version are candidates. Nothing is found by pattern or by age.
4. A path is kept, with the reason shown, when it is: outside `roots`; the project root or a folder that holds a root; the state directory or `trefoil.toml`; a git repository or part of one; matched by `protect`; shared with any version that is kept (the accepted one, or one with no verdict), in either direction; a link, or reached through one. Links inside a removed folder are removed as links; what they point at is not touched.
5. Each path is checked again right before it goes, against the ledger as it is then. A verdict changed in between stops the removal.
6. One failed removal (a file in use) is reported and the rest goes on; the exit code is 1.

**Not built.** No removal by age or size alone; no automatic verdict (the request screen of section 8.13 of [GOVERNOR.md](GOVERNOR.md) informs the owner, it does not accept for him); nothing outside the machine (cloud copies, remote caches).

## 2. The crew channel and the phone page

**What the owner asked.** A channel where the AIs talk, and a phone view, so that what each AI is busy with and how far it is can be seen, and so that they can supervise each other.

**Posts.** `.trefoil/channel.jsonl`, one post per line: `id`, `at`, `lane`, `kind` (`status`, `note`, `ask`, `answer`, `flag`), and for a status a `state` (`busy`, `idle`, `blocked`, `waiting`, `done`), an optional `task` and `progress` (0 to 100). An ask, an answer or a flag can name the lane it is `to` and the post it is about (`re`). Text is one line of at most 500 characters, and anything that looks like a secret is redacted before it is written, because the channel is read on other screens.

**Who posts.**

- A lane, from its own shell: `trefoil channel post --lane codex --state busy --task 12 --progress 40 "building the importer"`. To make this a habit, add one line to a seat's rules, for example: "Post your status with `trefoil channel post` when you start, when you are blocked, and when you finish."
- The governor, on its own: when a governed task ends it posts what it saw (`by: governor`, state `done` or `blocked`). `[channel] auto_post = false` turns that off.
- The owner: `trefoil channel post --lane owner --kind answer --re ID "..."`.

**Mutual supervision: the board.** `trefoil channel board` sets, lane by lane, what the lane said next to what the governor's decision log recorded (tasks released to it, how they ended), and prints a `CHECK` line wherever the two differ:

- the lane says a task is done, the governor recorded it as failed, or the queue has not ended it;
- the lane says it is busy on a task that already ended;
- the lane says it is idle while a task released to it has no recorded end;
- a busy lane has said nothing for longer than `stale_minutes`, or a running lane never posted.

A lane's own claim never overwrites the record, and the record never overwrites the claim: both are shown. Any lane can raise a `flag` about another lane's post; flags and asks stay on the board until a post answers them (`--re ID`). A flag is a quick marker; the feedback reports of section 4 are the record that is judged and counted.

**The phone page.** One self-contained HTML page: no script, nothing fetched, one column, light and dark, every value escaped. It shows each lane's state, task, progress bar and checks, the open asks, and the recent posts. It reloads itself every `refresh_seconds` (0 turns that off). Two ways to get it onto a phone, both built:

| Route | Command | What it needs |
| --- | --- | --- |
| A file | `trefoil channel html FILE [--watch S]` | a folder the owner already syncs to the phone; no listener on the machine |
| A local server | `trefoil channel serve [--host H] [--port P]` | the phone on the same network |

`serve` answers `GET /` (the page) and `GET /board.json`, and nothing else: no writes, no files. By default it listens on `127.0.0.1` only. With another `--host` it needs a token of 16 characters or more in the address (`?t=...`); one is generated at start and printed on the owner's terminal, or taken from `TREFOIL_CHANNEL_TOKEN`. The page is plain HTTP, so that route belongs on a network the owner trusts. Reaching it from outside the home network (a tunnel, a VPN) is the owner's setup, not Trefoil's.

**Settings.**

```toml
[channel]
stale_minutes = 30
page_posts = 40
refresh_seconds = 30
auto_post = true
port = 8737
```

**Not built.** Push notifications; a native app; posting from the phone (the page is read-only); a post when the governor releases a task (the board reads releases from the decision log instead, so nothing in the tick changed); MCP tools for the channel.

## 3. Scores and points

**What the owner asked.** A points system: for each model generation or AI, record how correct it is and how effectively it spends, and why. He listed dimensions as examples (token conversion efficiency, tokens used, goal drift, honesty, backend, frontend, commanding accuracy, requirements work, creativity, companionship, "and so on"), and set one condition: the algorithm must not be rigid; it has to rest on data produced in real use, or it does not motivate.

**Evidence, not opinions.** `.trefoil/score-events.jsonl` holds one line per observation: who (`lane`, and `model` when known), which `dimension`, a `value` from 0 to 1, a `weight`, the `source`, and `why`. A reason is required; an observation without one is refused. Where evidence comes from:

| Source | Dimension | When |
| --- | --- | --- |
| The governor | `correctness`, and the skill dimension of the task's category or seat | a governed task ends (a quota stop, a lock, a cancel, a hard limit or a decline is not evidence about the work) |
| The request screen (GOVERNOR.md 8.13) | `goal_drift` | the result says `met`, `partly` or `not met` |
| The channel against the record | `honesty` | the lane said done or blocked about the task, and the governor saw how it ended |
| `USAGE.json` in the task folder, or `trefoil score usage` | `token_cost`, `token_conversion` | the run's own CLI reported its tokens |
| Feedback verdicts (section 4) | the dimension of the mistake's kind; `review_accuracy` for the reporter | a report is settled |
| The owner's verdicts on versions (section 1) | `acceptance` | a version is accepted or rejected |
| The owner | any, above all `creativity`, `companionship`, `commanding` | `trefoil score rate DIMENSION 0-10 --lane L --why "..."` |
| The entropy check (section 5) | `goal_drift` | a goal check is measured |

Nothing measures creativity or companionship by itself; those two have scores only when the owner rates them.

**How a score is computed.** Nothing in the formula is a fixed answer:

1. *Recency.* Each observation loses half its weight every `half_life_days` (30). A model is scored on what it does now.
2. *The crew's own baseline.* For each dimension the crew average is measured from the same evidence. A subject's score is `(its weighted sum + k x crew average) / (its weight + k)`, with `k = prior_strength` (4): three perfect runs are not yet a 100, sixty nearly are.
3. *Relative token cost.* A task's tokens are compared with the median of the same category in this project (with fewer than three, the median of all tasks): `1 / (1 + tokens / median)`. Token conversion is the share of tokens that went into work that was kept, so an expensive failure costs more than a cheap one.
4. *No data, no score.* Under `min_samples` (3) observations a dimension shows "not enough data". The overall score uses only dimensions with enough, each weighted by the owner's weight and by its confidence (`weight / (weight + k)`).
5. *Dimensions are data.* The defaults follow the owner's list. A new name in the evidence, or in `[scoring.dimensions]`, is a new dimension.
6. *Per generation.* A subject is `lane/model` when the model is known (the card's `model`, or `USAGE.json`), so a new generation starts its own record.

**Points.** The running total: each observation adds `weight x (value - crew average of its dimension) x 10`, with no decay. Doing better than the crew earns points, doing worse costs them. A dimension only one subject has evidence on is compared with the midpoint. Scores say how good a subject is now; points say how much it has contributed.

**Commands.** `trefoil score board [--json]`; `trefoil score why SUBJECT [--dimension D]` (the evidence, newest first, each with its reason); `trefoil score rate`; `trefoil score usage --lane L --tokens N [--kept | --not-kept]`. The channel page shows the scores.

**Settings.**

```toml
[scoring]
half_life_days = 30
prior_strength = 4
min_samples = 3
owner_weight = 3            # an owner's rating counts as three observations

[scoring.dimensions]
honesty = { weight = 2.0 }  # weight in the overall score; default 1
translation = { label = "Translation" }

[scoring.categories]         # which task categories count toward which skill dimension
backend = ["backend", "api", "server", "database"]

[scoring.seats]
commander = "commanding"
```

**What scores do not do.** They are shown, not obeyed: routing, release order and reroutes do not read them. A model does not work harder for a number; the number matters once it decides who gets the next task, and that switch is the owner's (PROPOSALS P26).

## 4. Feedback between lanes

**What the owner asked.** When a model makes a serious mistake in its own work, other models can report it on their own, and it is recorded; valid and wrong judgments are both quantified; this helps correction and cuts the questions to the owner that are not needed to move on.

**Reports.** `.trefoil/feedback.jsonl`. A report names the `reporter`, the `subject` (the lane whose work it is), a `kind` (`wrong_result`, `goal_drift`, `false_claim`, `bad_instruction`, `broke_rule`, `wasted_tokens`, `lax_review`, `other`), a `severity` (`minor`, `major`, `critical`), the `claim`, and optionally the `task`, the `evidence` (where to look) and the `correction` (what to do instead). A lane does not report itself.

**Verdicts.** A report is a claim until it is judged `valid`, `invalid` or `unclear`:

- *by the record:* when the governor sees a task fail, open `wrong_result` and `false_claim` reports about that task are confirmed. A task that ends well settles nothing.
- *by a third lane:* any lane that is neither the reporter nor the subject, with a reason.
- *by the owner:* final. Taken only at an interactive terminal.

The owner's newest verdict wins, then the record's, then the lanes' when they agree. Lanes that disagree make the report `disputed`.

**When the owner is asked** (`trefoil feedback inbox`): the report is disputed; the judge could not tell; its severity is in `ask_owner_for` (`critical` by default); or nobody judged it within `owner_after_hours` (24). Everything else is settled inside the crew, and `feedback stats` counts how many were ("settled without the owner").

**A reviewer who slacks** (the owner's addition of 2026-12-16: the copy seat sees the reviewer slack and reports it over the reviewer's head). Kind `lax_review`: the subject is the lane that reviewed, the claim is what it let through without checking. Any lane can file it; the reviewer cannot judge a report about itself, like any subject. Such a report is in the owner's inbox at once, while it is open, without the 24-hour wait (`ask_owner_at_once`), and leaves it when the record or a third lane has settled it. A valid one counts against the reviewer's `review_accuracy`. The owner's own verdicts judge reviewers as well, with no report needed: when he says `drifted` about a brief another lane's marks had passed, or `look-off` about a build a lane had scored as fine, that lane loses `review_accuracy`; when he agrees with the reviewer, it gains.

**The numbers** (`trefoil feedback stats`): per reporter, reports judged right and wrong, with a reliability figure (the lower end of the 90% Wilson interval, so two right out of two is not yet certain); per subject, confirmed mistakes by kind, and reports about it that were cleared; per judging lane, verdicts later upheld or overturned by the owner or the record. Settled reports feed the scores: a confirmed mistake counts against the subject on the dimension of its kind, weighted by severity; the reporter's `review_accuracy` gains from a right report and loses from a wrong one. A cleared report costs its subject nothing.

**Correction.** `trefoil feedback digest LANE` prints that lane's confirmed mistakes with their corrections, newest first: the lines to put into its next brief.

**Settings.**

```toml
[feedback]
owner_after_hours = 24
ask_owner_for = ["critical"]
ask_owner_at_once = ["lax_review"]   # kinds he sees while they are open
```

**Not built.** The governor does not hold or stop a task because of a report (a report never touches a task); digests are not inserted into briefs automatically; no report is filed automatically from a board check.

## 5. Entropy: how much of the owner's request a task still carries

**What the owner asked.** An entropy number: when the goal of a task and the requirements drift apart, his request has been compressed in the context to nearly nothing; then he, by interaction or by a check, compares the goal with the present result before the work goes on, so that the entropy of a running task stays reasonable. In his later words: entropy counts the part of his first instruction that was weakened while the task ran.

**The number.** 0 means all of his request is there, 1 means none of it. It is always the weighted share of *criteria* that were lost, so it can be shown as a list: which of his points are gone.

**Criteria.** His sealed words (`trefoil seal`, D49) are read as numbered criteria, `C1`, `C2` and so on: one per list item or sentence; a remark in brackets stays with its sentence. A criterion with a must or a must-not in it (`不可以`, `必须`, `never`, `must`) is *hard* and counts twice. `trefoil entropy criteria` shows the reading. It is a first reading: the owner replaces it with his own list (`trefoil entropy criteria --set FILE`, one per line, a hard one starts with `!`), taken only at an interactive terminal. A brief for one part of the work says which criteria it covers (`Criteria in scope: C1, C3-C5`, or `criteria` in the card); the others are shown as out of scope.

**Two measurements.**

- *Marks, by another lane.* A different lane marks each criterion `met`, `violated` or `dropped` in `GOAL_CHECK.md` in the task folder. `trefoil entropy request FOLDER` writes what it is asked (`GOAL_CHECK_REQUEST.md`: his words, the criteria, the brief or `--result FILE`); `trefoil entropy judge FOLDER` runs the command the owner configured under `[entropy.judge]` and keeps its answer. The file names the brief it was made for (a fingerprint) and who checked; a check for another version of the brief, without a checker, or by the task's own lane is not counted.
- *Words, by counting.* With no marks: how much of each criterion's wording the brief still carries outside the verbatim line (Latin words; pairs of neighbouring CJK characters; wording shared by many criteria weighs less). Half of a criterion's wording counts as carried, since a faithful rewording keeps about that much. A brief that adds almost nothing to his words has rewritten nothing (entropy 0). When his words and the brief are in different scripts, shared wording says nothing: the result is `unmeasured` and marks are needed.

**Levels and the hold.** `ok`, `watch`, `high`. At every new release (`[entropy] check = "hold"`; while `check` is not set in `trefoil.toml`, only a brief whose request the owner sealed is held and every other one is noted, so an upgrade starts by noting: GOVERNOR.md 8.13, D74):

- marks at or above `marks_hold_at` (0.5), or any hard criterion marked dropped or violated: the task is held, and the reason lists the criteria and the checker's reasons;
- words at or above the threshold (0.75 to start with: the brief keeps under a quarter of his request): the task is held *once the threshold has been fitted to production*; before that it is released with a warning that names the lost criteria and asks for marks (`words_hold = "fitted"`; `"always"` holds from the first day, `"never"` only warns).

A hold lifts when another lane's marks show the goal is kept, when the brief is repaired (a changed brief is a new brief), or when the owner has compared goal and brief himself: `trefoil entropy confirm FOLDER`. `trefoil entropy drifted FOLDER` records the opposite and keeps it held. Both are taken only at an interactive terminal. `trefoil entropy check FOLDER` shows the same measurement by hand and exits with 1 when the task would be held.

**At the finish.** Every finished governed task whose brief carries his request is measured again and logged in `.trefoil/entropy.jsonl`, with what its request check said (D49). A `GOAL_CHECK.md` written during the run is read as marks on the result; those marks become `goal_drift` evidence for the lane's score (section 3). The word count never scores anyone. The phone page lists the latest high measurements.

**The threshold is fitted, not fixed.** `trefoil entropy calibrate` shows it. Labels come from production only: the owner's `confirm` and `drifted`, the request check of finished tasks, and tasks a goal-drift report judged valid was about (section 4). With `min_labels` (20) of them, and both kinds present, the threshold becomes the value that minimizes needless questions times `ask_cost` plus missed drifts times `miss_cost`, kept inside `hold_min` .. `hold_max`. Each time the owner confirms a held brief, that is one needless question on record, and the threshold moves away from it.

**Settings.**

```toml
[entropy]
check = "hold"          # hold | note | off
words_hold = "fitted"   # fitted | always | never
hold_at = 0.75
watch_at = 0.4
marks_hold_at = 0.5
hard_weight = 2.0
calibrate = true
min_labels = 20
ask_cost = 1.0
miss_cost = 3.0
hold_min = 0.5
hold_max = 0.95

[entropy.judge]
lane = "gemini"
command = ["gemini", "-p"]   # reads the request on standard input, prints the marks
timeout_seconds = 600
```

**Not built.** The governor does not start a goal check by itself (P29); a running task is never stopped or paused for entropy, only the next release waits; meaning is not compared by an embedding model (P30); the seat templates do not yet ask for the scope line.

## 6. The look: the work against the owner's references

**What the owner asked.** As soon as the work has moved away from what he first had in mind, he is pulled back. His example: he asks for a AAA-level game, and while the AI works it becomes the style of a cheap browser game; a person has to step in. He accepted the proposal to seal reference pictures or clips with his words, take pictures of the present build at each checkpoint, have a different model score how close they are, and pull him back early with what looks off (REQUIREMENTS, the addition of 2026-12-16).

**Why section 5 does not see it.** Every written criterion can still read `met` (there is combat, there is a map, there is a story). What drifted is the look, and the look is only seen by looking.

**References.** `trefoil entropy refs --add FILE ...` seals pictures (`.png`, `.jpg`, `.webp`, `.gif`, `.bmp`) or clips (`.mp4`, `.webm`, `.mov`, `.mkv`) for the newest sealed words, or for `--seal ID`. Taken only at an interactive terminal, since they are the owner's. A sealed reference is its path and the SHA-256 of its content in `.trefoil/references.jsonl`, tied to the seal of his words; the set has its own fingerprint. The file itself stays where it is (P40). A file that changed or is gone is no longer his reference: `trefoil entropy refs` says so and no look is taken until he seals again (`--replace`). `--clear` removes the references of a request; a request without references has no look check. At most 20 per request.

**Shots.** The present state of the work, as pictures or clips: the newest `max_shots` files under `[entropy.look] shots` (globs from the project root, `shots/*` by default). `capture` is an optional command of the owner's that makes them (it starts the build and takes screenshots, for example); Trefoil starts it in the project root and waits for it, and only when `trefoil entropy look-judge` is run.

**A look check.** Another lane is shown his words, the references and the shots, and answers with one number and a list:

```
Look: 0.35
Off: flat lighting, no shadows, where the references have volumetric light
Off: interface built from stock buttons and gradients
```

0 is nothing like the references, 1 is the same level and style (`35%` and `7/10` are read too). `trefoil entropy look-judge` captures, runs the command under `[entropy.look]` (or the one under `[entropy.judge]`) with the request on standard input and the project root as working directory, and records the answer; the model behind that command has to be one that can open pictures. `trefoil entropy look-request` writes `LOOK_CHECK_REQUEST.md` for a lane that answers by hand, and `trefoil entropy look-answer FILE --by LANE` records its answer. A look is a row in `.trefoil/entropy.jsonl` with the fingerprints of the references and of the shots, who looked and whose work was on the screen. A look without a name, or by the lane whose work it is, is kept and not counted.

**Levels and the hold.** `trefoil entropy look` shows where a request stands; exit code 1 when its releases are held.

- `high`: the latest counted look is under the line (`hold_below`, 0.5), or it fell by `drop` (0.25) from the best look this request had, wherever it ended. A slow slide from 0.9 to 0.6 is the owner's example and is caught by the fall, not by the line.
- `watch`: under `watch_below` (0.7), or fallen by half of `drop`.
- `ok`, `unmeasured` (references sealed, nobody has looked yet).

With `check = "hold"` the governor holds **every** new release whose brief carries that request while the look is `high`; the reason names the number, who looked and what looks off. A look belongs to the request, not to one task: when the game looks wrong, more tasks under the same request make it worse. The governor reads only the log at each tick; it opens no picture and starts nothing. Running work is never stopped or paused (D35).

The hold lifts when a later counted look is back above the line, or when the owner has looked himself: `trefoil entropy look-ok` (at an interactive terminal). After his ok the look he accepted is the baseline: he is asked again only if it falls further. `trefoil entropy look-off` records the opposite and holds until a later look by another lane is back above the line. The phone page lists requests whose look is off.

**When a look is due.** The governor counts the tasks finished under the request since anybody looked; from `due_after` (3) it warns on each release that a look is due. It does not run the look itself (P40).

**The line is fitted.** It starts at `hold_below` and is then fitted to the owner's own `look-ok` and `look-off` verdicts on builds that had been scored, with the same rule and costs as the words threshold in section 5 (`min_labels`, `ask_cost`, `miss_cost`), kept between 0.2 and 0.8.

**Scores.** A counted look is `goal_drift` evidence for the lane whose work was on the screen. The owner's verdict on a scored build judges the lane that looked (section 4).

**Settings.**

```toml
[entropy.look]
check = "hold"            # hold | note | off
shots = ["shots/*"]       # where the pictures of the present work are, from the project root
max_shots = 6
hold_below = 0.5
watch_below = 0.7
drop = 0.25
due_after = 3
lane = "gemini"           # who looks; falls back to [entropy.judge]
command = ["gemini", "-p"]
timeout_seconds = 600
capture = []              # optional: the owner's command that makes the shots
capture_timeout_seconds = 300
```

**Not built.** Trefoil takes no screenshot and compares no pixels itself: the capture command and the model that looks are the owner's. It does not check that the looking lane is from another vendor than the working lane, only that it is another lane. The governor does not start a look at a checkpoint by itself, and references are not copied into the state folder (both P40). Clips are passed as files; whether the looking model can open them is not checked.
