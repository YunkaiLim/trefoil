# Trefoil v1.1: governor mode, seats, guards

This document adds to `DESIGN.md`. Requirements are in `REQUIREMENTS.md` ("v1.1 owner requirements"), decisions D33-D41 are in `DECISIONS.md`. Section 8 records where the built code differs from the first design, and `docs/examples/governor.toml` is a complete, commented configuration. It was written after the first weeks of running many AI coding and writing jobs on one Windows workstation. Every rule here comes from a failure that happened there.

## 1. Goals

| # | The owner can... | Built by |
| --- | --- | --- |
| G1 | turn every repeated failure into a code-enforced guard with a test, not a note | `guards`, `failures`, `trefoil guards propose` |
| G2 | let Trefoil choose effort, model and time per job from the remaining quota, and order the queue | `effort`, `planner` |
| G3 | send work one vendor refuses or does badly to a lane that does it, with the owner's authorization carried in the brief and hard limits kept everywhere | `routing`, card fields `owner_authorization`, `[policy] hard_limits` |
| G4 | get periodic reports, and run "full power" (every lane at its top effort) only after confirming it | `report`, `trefoil power` |
| G5 | pick a production method (AI 3D service, manual modeling, local kitbash; video by code, online diffusion or local model) from measured hardware ceilings | `methods` |
| G6 | run any compatible mix of engine, browser, phone, RAM, VRAM and GPU jobs at once, and hold the rest | `resources`, `locks` |
| G7 | keep the machine responsive: never start work that would push RAM, VRAM or CPU past the owner's limits | `hardware` (absolute limits, averaged CPU, nvidia-smi) |
| G8 | brief each seat so the model uses its own judgment: commander, executor, writer | `seats`, `brieflint`, preflight |

## 2. Governor mode (D33)

Many people already run a job queue (pueue here). Replacing it is risky while jobs run. In governor mode Trefoil does not start agent processes. It decides **when** each external task may start and uses the queue's own commands to release it.

```
 external queue (pueue)  <-- release: enqueue / start-by-id / parallel
        |  status --json
        v
 ExternalTask list --profile--> JobView + resources + effort + seat
        |
 Snapshot(hardware avg, locks, running by class/resource/lane, quota holds)
        |
 guards (refuse/hold/warn)  ->  scheduler.decide  ->  cap_reasons
        |
 decision log (.trefoil/governor.jsonl) + status view + report
```

Rules:

1. **Only release, never stop.** The governor acts on tasks that are Stashed, Queued or Paused-by-the-governor. It never pauses, kills or signals a Running task (REQUIREMENTS 1, "hands off").
2. **Held means stashed.** A governed group keeps its parallel setting at the lane cap. New work is submitted stashed. The governor enqueues one task per release. Opt-in delayed quota copies are the exception. At expiry the external scheduler can start a copy between governor checks (section 8.4).
3. **One source of truth per fact.** Task state comes from the external queue. Admission reasons and history come from Trefoil's decision log. Queue writes consist of release commands, parallel settings for governed groups and the opt-in quota copy in D41.
4. **Shadow first.** `trefoil gov shadow` computes and logs every decision without acting. `trefoil gov run` acts. Switching needs no restart of the external queue. Both take `--once`, `--interval S` (default 30) and `--ticks N`; `trefoil gov status` shows the last decision per task and `trefoil gov explain TASK_ID` shows why a task is released, held or skipped right now, without writing anything.
5. **Warm-up.** A task the external queue started less than `warmup_seconds` ago counts as "warming": its expected RAM/VRAM is added to the reading (the load is not visible yet).

### 2.1 Task profile

`profile(task) -> TaskProfile(lane, seat, resources, effort, effort_reason, estimate_minutes, tags, folder)`.

- Lane: `[governor.groups]` maps an external group to a lane.
- Folder: the task directory, found by a configurable regex over the command line; the first capture group that matched is the folder. The default reads `--task-dir "a path with spaces"`, `--task-dir 'quoted'` and `--task-dir bare/path`. A governed task whose command names a folder that does not exist is held with that reason.
- Effort: `EFFORT.txt` in the folder, else the card front matter, else `effort.tier()` through the planner (section 8.2).
- Resources: `RESOURCES.txt` (one per line) or card field `resources`, else inferred by `[governor.infer]` regex rules over the brief (for example a brief that mentions the engine lock helper needs `engine`). Every matching rule adds its resources; an amount (`ram_mb`, `vram_mb`) given more than once takes the larger value, the conservative reading, and the profile note says so.

## 3. Resources and locks (G6, G7)

A resource is anything with a capacity. Built-in kinds:

| kind | capacity | how it is read |
| --- | --- | --- |
| `slot:<name>` | integer from config (engine 1, browser 1, phone 1, gpu-heavy 1) | running tasks that declared it |
| `ram_mb` | free RAM minus `ram_reserve_mb` | psutil, minus warming estimates |
| `vram_mb` | free VRAM minus `vram_reserve_mb` | nvidia-smi or NVML |
| `cpu` | `cpu_avg_max` percent over the last N samples | psutil samples kept by the governor |
| `lock:<name>` | 1 | a lock file another process owns (`locks`) |

A task is admissible when every resource it declares fits at the same moment. Tasks with disjoint resource sets run together; that is the "combination" the owner wants (an engine job + a browser job + two text jobs, for example). Locks are read-only for Trefoil: three formats are supported (`pid|owner|iso`, `owner HH:MM`, directory with an `owner` file) and a lock is never removed.

Absolute limits are first class (D34). Percent thresholds stay for compatibility, but a workstation with a 16 GB card that idles at 91 % VRAM needs "used VRAM below 6000 MB for GPU jobs", not "below 90 %".

## 4. Effort and planning (G2)

`effort.tier(brief, task_type, lane) -> (effort, reasons)` uses a rule table from config (keywords, size, task type) and clamps to the lane's `max_effort`. It always prints the reason. The planner adjusts in this order:

1. **Hard caps** (lane `max_parallel`, account caps): never raised by a card or by the planner.
2. **Quota**: remaining minutes and time to reset per lane. Low remaining quota lowers non-critical jobs by one tier; a window that resets soon with a large unused balance produces a "use it" suggestion in the report (never an automatic upgrade).
3. **Worst fallback**: the effort must be valid on every engine in the job's fallback chain. A tier that maps to the most expensive model on a fallback engine needs that engine's approval file.
4. **Streak guard**: the fifth release in a row on one lane at one effort inside 30 minutes is refused unless a reason is given (`same_effort_reason` or `SAME_EFFORT_OK.txt`; section 8.3).

**Full power** (`trefoil power full --until 2h`): every lane at its top allowed effort. Owner caps, parallel limits and account caps stay as they are. The owner confirms it at an interactive terminal by typing the phrase shown with a one-time code; without a terminal (a script, an agent's shell, redirected input) it is refused. The end may lie at most `[power] max_hours` ahead (default 24); start, refusals and end are logged with the time, and it ends by itself.

## 5. Guards: failures become code (G1)

A guard is a named rule: `Guard(name, incident, applies, detect, action, reason)`. Actions: `refuse` (at submit), `hold` (at admission), `warn`, `require:<file>` (an approval file in the task folder). Built-in guards are Python. Project guards are declarative TOML:

```toml
[[guards.rules]]
name = "time-box-required"
incident = "a job ran nine hours with no stop point"
when.brief_missing = "(?i)time ?box"
action = "refuse"
```

`trefoil guards test` runs every guard's own examples (`examples.pass`, `examples.fail`), so a project rule cannot ship without a test. The full list is in `GUARDS.md`.

`failures.classify(result, log_tail) -> FailureClass` maps exit codes and log patterns to a class (quota, lock-timeout, build-broken, transient, cancelled, time-box, declined, punted, unknown). Each class has a default handling (hold lane until reset, requeue later, block dependents, retry once, nothing, warn, reroute). An `unknown` class seen twice writes a guard proposal to `.trefoil/proposals/` with the evidence, for the commander to accept with `trefoil guards accept NAME`.

## 6. Seats and briefs (G8, G3)

Three seats, each mapped to a lane in config, because the model in each seat changes over time:

- **Commander**: allocates briefs, locks and tasks; reviews; controls merges and permissions; curates architecture; aesthetic control; research.
- **Executor**: builds, retrospects, optimizes. Before starting it writes `PREFLIGHT.md` (what it understood, risks, missing inputs, its plan, `go` or `blocked: <why>`), then executes with its own judgment.
- **Writer**: lowers AI flavour in copy; audits the commander's rules for contradictions and raises them to the owner; divergent, persona and tension-rich writing the other seats tend to over-trim.

`brieflint` checks a brief before submit (rules in `seats/LINT.md`): goal and why present, acceptance present, time box relative to start, paths exist, room for the executor's judgment, no contradictory instructions, hard limits block attached. Seat templates live in `seats/`.

**Decline protocol.** A seat that will not do a task says so in plain words, with the reason, in its result. It never pretends to work or returns a partial result as complete. The commander may route in-scope work to another seat or lane.

**Routing.** Outcomes are recorded per lane and task category, including `declined` and `punted`. A punt is an answer whose only advice is to contact support, visit a shop or hire a professional, with no concrete step; it counts as a decline. `routing.next_lane(category)` prefers lanes with the best recent pass rate. Cards may carry `owner_authorization` ("the device is the user's own", "the user owns the system under test"); it is put at the top of the brief. `[policy] hard_limits` is a list of content limits that blocks a card in every lane; routing never moves a card around a hard limit.

## 7. Reports and methods (G4, G5)

`trefoil report` and the `[report] every_minutes` timer cover completions, holds, failures, quota and suggestions. A separate idle notification uses the same hook even when the timer is off.

`methods.suggest(kind, need)` probes hardware ceilings (VRAM, RAM, disk, CPU cores) and reads the owner's method table from config to recommend, with reasons, how to make a 3D asset (AI 3D service, manual or pro modeling, local kitbash from existing parts) or a video (code/engine capture, online diffusion, local model).

## 8. As built (v1.1 integration)

The modules above are wired together in `trefoil.wiring` (`build_governor`) and exposed by `trefoil.cli_gov`. Where the code differs from sections 1-7, the code and this section are right.

### 8.1 The tick

`Governor.tick(mode)` reads `pueue status --json` once, then: lowers each governed group's parallel to its lane's `max_parallel` when it is higher or unlimited (run mode, first tick only; a lower limit is the owner's and is left alone unless `[governor] raise_parallel = true`; later drift is a note), reads the hardware (CPU averaged by the governor when the backend does not), reads the lock files (a lock file that cannot be parsed counts as held), restores the lane holds of earlier finished tasks from the decision log (first tick only), profiles every task (one unreadable task folder holds that task, never the tick), hands finished tasks to the outcome handler (8.4), and walks the candidates (Stashed, Queued, or Paused on the governor's behalf in a governed group). The order comes from one `planner.plan` over all candidates: priority, then the lane under less quota pressure, then id. Every hold reason is listed, not only the first: group paused or full, dependencies not `Done (Success)`, `scheduler.cap_reasons`, one release per lane per pass, quota holds, resources and hardware (`resources.check`), and guards. Slots are counted from Running tasks plus the tasks the governor released that have not started yet (warming): a paused task does not run, so it holds no group, lane or named resource slot. A release is `enqueue` for a stashed task and `start` for a queued or paused one. The guards of each candidate see the tasks released earlier in the same pass, on any lane, as starting. In run mode a queued task the governor holds **or refuses** is stashed again (`stash_held_queued`), so the queue's own scheduler cannot start it. A task stashed with a future `enqueue_at` is skipped with the reason. A paused task listed in `[governor] paused_by_governor` was admitted before it was paused, so no guard, dependency or brief check runs on it again; it is resumed (`start`) when its group and lane are below their caps and the hardware and locks allow (its memory is already in the reading, so only the thresholds count). Resumes go before every new release: they are assessed first, and while a resumable task waits in a lane nothing new is released into that lane, so the running count never passes the cap once it runs again. It is resumed once; the resumed ids are kept in `.trefoil/governor_resumed.json`, so a later pause (the owner's: the governor never pauses) is respected after a restart too. Every other paused task of a governed group (paused outside the governor, or paused again after its one resume) is left alone, is not counted, and is named in one tick note whenever that set changes; `gov explain` says why. A lock whose owner line names a task's label or folder counts as that task's own only for a paused task being resumed; for a task that never ran, it belongs to someone else.

A task that wants a GPU is held when there is no GPU reading (the probe failed or timed out) while a VRAM limit applies to it; only `[hardware] gpu_probe = "none"` turns that into a note. Each decision notes the model its tier becomes on the lane (`model: ...`); `gov explain` shows it too.

Decisions go to `.trefoil/governor.jsonl` (`at, mode, task, decision, lane, status, via, reasons, notes, taken, group, label`, and `effort` when the task's tier is known, plus `event: parallel | error | outcome | idle` lines). A decision that has not changed since the last tick is not written again.

### 8.2 Effort in governor mode

A task of a governed group without `EFFORT.txt` or an `effort` in its card gets a tier from `effort.tier` through `planner.plan`: a lane with less than `[effort.planner] low_quota_percent` of its window left lowers a non-critical tier by one, and full power puts it at the lane's top allowed tier (never above an owner cap or the task type's ceiling). Quota windows are filled from the external queue: a lane's usage is the run time of its governed tasks inside the window. In shadow mode the chosen tier and its reasons are a note on the decision. In run mode the governor writes `EFFORT.txt` (and `EFFORT_REASON.txt`) into the task folder just before the release, never over an existing file; a tier it cannot write holds the task. With `write_effort = false` it only reports.

### 8.3 Guards in governor mode

`guard_eval` builds a `guards.GuardContext` per candidate: the brief file, the task folder listing (bounded), a profile from the card front matter (goal, task type, category, time box, model, fallbacks, `allowed_writes` or `ALLOWED_WRITES.txt` with the project root, `same_effort_reason`, round ...), the running tasks and free disk, and `REVIEW.json` / `MANIFEST.json` from the folder as records. History holds one `submit` per earlier task of a governed group and one `cancel` per task that ended `Killed`. The context's time is the task's submission time, so `restart-same-goal` judges it as submitted and does not flip from tick to tick. `effort-streak` follows `[guards] effort_streak_at`: `release` (the default) counts the governor's own consecutive releases on the task's lane at the same effort inside `effort_streak_minutes`, read from the decision log of the same mode (run mode counts releases the queue took; resumes are not counted) plus the releases earlier in the same pass, and judges the task at the tick; `submit` leaves the rule to the owner's submit tool, so the governor skips it; `off` turns it off. A card's `same_effort_reason` or a `SAME_EFFORT_OK.txt` in the task folder passes. Finished tasks' folders and old submission times are never counted.

`refuse` becomes **skip** (the task stays stashed, and a queued one is stashed in run mode; the owner changes the brief or disables the guard), `hold` and an unmet `require:<file>` become **hold**, `warn` is a note, and a guard that raises holds the task. The built-in guards apply to external tasks too, so a brief without a time box is skipped until it has one; list the guards a queue cannot meet in `[guards] disabled`. `brief-scope-vs-allowed-writes` reads only path-shaped targets in write contexts and resolves a relative path under the task folder, the project root and each absolute write-list entry (GUARDS.md), so locale lists, extension lists, words with slashes, paths under the task folder and folders named only as context no longer refuse a task. Besides the guards:

- a card whose goal or brief matches a `[policy] hard_limits` pattern, or that a lane declined under a hard limit (`routing.jsonl`), is refused in every lane (`hard-limit [name]: ...`, D39);
- a stated effort (`EFFORT.txt` or the card's `effort`) above the owner's lane cap or the task type's ceiling, or one the lane does not accept, is refused (`effort-cap: ...`); it is not clamped, because the task's launcher reads the stated tier;
- a tier that becomes a premium model on the lane (`[effort.lanes.<lane>] premium_from`, `premium_models`) holds the task until the lane's approval file is in its folder.

The goal used by `duplicate-goal-running` and `restart-same-goal` is the card's `goal`, else the first line under `## Goal`, else the `# ` title, else the front matter's `subject` or `brief`, else the first line that is not the owner's authorization or the verbatim request. The release streak survives a restart because it is read from the decision log. `[effort] streak_limit` and `streak_window_minutes` set the `effort-streak` guard when `[guards] effort_streak` and `effort_streak_minutes` are not set; setting both tables differently is a configuration error.

### 8.4 Finished tasks

Each finished task of a governed group is handled once per mode; `.trefoil/governor_seen.json` (run) and `.trefoil/governor_seen.shadow.json` (shadow) remember which, so a shadow process never uses up an outcome that run mode must act on. On the very first run of a mode the tasks that are already finished are only marked as seen, so old failures do not hold lanes now; lane holds that are still running are restored from the `outcome` rows of the decision log instead, whichever mode wrote them. Shadow mode records nothing for routing and counts nothing for guard proposals. For the others, `failures.classify` reads the exit result from the queue, the last `log_lines` lines of `pueue log` and the final answer from `answer_files` in the task folder (files older than the run are ignored). After a failed exit the class whose matching line comes last in the log wins; a lane's `exhaustion_patterns` match whole words in the log only. After a clean exit the answer counts as a quota or content-filter stop only when it is nothing but the vendor's message. The decline line of `seats/DECLINE.md` (`DECLINED (<class>): ...`) counts as `declined`; an answer that opens by saying the task cannot be done and backs it with technical evidence is `limit`; an executor's preflight verdict `blocked: ...` (or a fresh `NEEDS_LEAD.md` that opens with `blocked:`) is `blocked`. The handling stays on the release side:

| Class | What the governor does |
| --- | --- |
| `quota` | hold new releases until the vendor reset or local deadline. Run mode persists the hold and can submit one opt-in copy (D41) |
| `declined`, `punted` | the outcome is recorded for routing and a reroute suggestion (`routing.next_lane`, among lanes a governed group runs) is logged; a hard limit blocks the card in every lane |
| `limit` | recorded for routing as `limit` (the lane is not asked again for the card) and a note to check the evidence |
| `blocked` | a note for the commander; not recorded for routing (the brief lacked something, not the lane) |
| `unknown` | counted; the second sighting writes a guard proposal (`trefoil guards proposals`, `trefoil guards accept NAME`) |
| `lock-timeout`, `transient`, `build-broken`, `time-box`, `content-filter`, `cancelled` | a note saying what to do; dependents of a broken build stay held by their dependency |

The governor leaves the finished record intact. Outcomes `ok`, `declined`, `punted`, `limit`, `build-broken`, `time-box` and `unknown` go to `.trefoil/routing.jsonl` in run mode (a clean run counts as `passed`); quota, cancellation, lock waits, network errors, content filters and stated blockers say nothing about a lane's work and are not recorded there. Outcome lines in the decision log carry `decision: finished | failed` and `class`, which the report reads.

#### Quota reset time

The clock starts at the queue's task end, or at observation if the queue omitted the end. Both the governor and the built-in worker use a usable vendor hint ahead of local policy. For example, a task ending at 00:00 UTC with `Resets in 4h2m47s` can resume at 04:02:47 UTC even if the governor discovers it later. The vendor hold is capped at eight days from the end.

- Durations include `Resets in 139h10m18s` and `resets in 37 minutes`.
- A clock such as `resets 12:20pm (Asia/Singapore)` means the next occurrence in that IANA zone. The packaged `tzdata` supplies zones on Windows.
- `try again at 2026-12-20T14:42:00+08:00` respects the offset. A time without an offset, such as `until 2026-12-20 14:42`, means UTC.

Missing, malformed or already stale hints use the existing policy. An explicit `cooldown_minutes` overrides the configured window. Otherwise use that window's end, or 15 minutes without a window. A valid deadline that passed between completion and observation leaves no new hold. An existing longer hold still applies.

#### Re-queue after quota (D41)

Set these keys in the existing lane table to opt in. Defaults are `false` and `[]`.

```toml
[lanes.codex]
requeue_on_quota = true
fallback_lanes = ["gemini", "claude"]
```

Only a newly observed `quota` outcome in a governed group qualifies. The governor leaves the failed task and all running processes alone. It copies the command and working directory into a new task and appends `-rq` to the label (or task ID for an unlabeled original). Reserve that suffix for copies. A copy can hold its lane but cannot generate another copy. The command must be safe to repeat from the same folder. Any continuation from a checkpoint is the command's responsibility.

1. The governor applies all holds in the snapshot first. It tries fallback lanes in order, skipping held or disabled lanes and those without a running governed group. The first match gets a stashed copy with no delay for the next admission check. Changing groups does not rewrite a vendor-specific launcher. Configure fallbacks only when the same command and paths work there.
2. Otherwise it keeps the original group. For a future hold end it requests `pueue add --delay <seconds>` using the remaining time rounded up at submission. The outcome note records the UTC deadline. For an elapsed hold it adds a stashed copy without a delay. A delayed copy is scheduled by pueue itself. New holds or resource limits imposed after submission may take effect too late if pueue starts it before the next governor tick.
3. Run mode saves the original ID and completion time in `governor_seen.json` before adding. A state write failure prevents submission. If the process stops between saving and adding, or the add result is uncertain, check the queue manually. The governor avoids a duplicate by making at most one attempt. Use a single run-mode governor per queue. Shadow logs `would re-queue` in its outcome notes and submits nothing.

#### Idle events and refill reports

Both loops watch governed lanes at each successful poll. A lane qualifies with a free group and lane slot, available shared-account capacity, no active hold, no known exhausted window and no pending work. Queued, stashed and paused work count as waiting. A partially occupied lane can qualify. A lane without a quota window shows `quota unknown`.

The first qualifying poll starts the timer. After **more than** `[report] idle_minutes` (default 10), the loop writes one `event = "idle"` row per lane to `.trefoil/governor.jsonl`. Losing any condition ends the episode. Each loop keeps its own in-memory timer, so restarting starts observation afresh. Use a continuous loop to monitor idle time.

In run mode a configured `[report] hook` receives one short Markdown report for all newly idle lanes in the tick. The adjacent JSON contains the same events. The path uses `idle-report-*.md` under `[report] dir`. The idle report leaves the periodic cursor alone. Hook and file errors are reported and the loop continues. Shadow logs events without calling hooks. These alerts let the operator refill the queue and never manufacture jobs.

### 8.5 Differences from sections 5-7

- `failures.classify(exit_result, log_tail, final_text, *, quota_patterns)` takes the final answer too and returns `FailureClass(kind, evidence, reset_hint)`. Kinds add `content-filter` (handling `hold_for_rewording`), `limit` and `blocked` (handling `warn`) and the non-failure `ok`; `unknown` has the handling `propose_guard`.
- `GuardContext` also carries `records` (review record, manifest) and `settings` (the `[guards]` keys), so examples state the settings they need.
- Routing is `routing.next_lane(category, history, candidates, policy, *, card, text)` and returns `RouteDecision(lane, reason, refused, limit, scores)`. Results are `passed`, `failed`, `declined`, `punted` and `limit`; a decline can carry a class (`hard-limit`, `fit`, `capacity`, `rule-conflict`).
- The preflight verdict is `go` or `blocked: <why>`; `GO-WITH-NOTES` and `HOLD` are also read.
- `trefoil report` builds the report from the decision log, the external queue and the quota left, adds a "Modes" section (full power, dated effort caps and their end, lane holds) and delivers it to `[report] dir` plus the optional hook. Both governor modes write periodic reports every `[report] every_minutes` and call `FullPower.sweep()` on every loop. Shadow suppresses every delivery hook. A report covers the time since the previous report; with none on record, and for the first report a `gov` loop writes, it covers the last `[report] first_window_hours` (24; never back past the previous report; 0 = everything on record). A "Now" table counts each lane's tasks as running, paused, held (waiting with a reason on record, guard refusals included), stashed (no hold on record) and queued; the Markdown lists are capped at `[report] list_limit` lines (30) plus "and N more", while the JSON keeps every entry.
- The pueue client gained one read-only call, `log` (`pueue log ID --json --lines N`), for classifying finished tasks.

### 8.6 Commands

| Command | Does |
| --- | --- |
| `trefoil gov shadow [--once] [--interval S] [--ticks N]` | decide and log; release nothing |
| `trefoil gov run [--once] [--interval S] [--ticks N]` | decide, log and release |
| `trefoil gov status [--limit N] [--json]` | the last record per task, lane holds, full power |
| `trefoil gov explain TASK_ID` | profile, effort, decision, guard hits or finished-task class; writes nothing |
| `trefoil quick BRIEF --area A --lane L --dir D [--why W] [--dry-run] [--force]` | a task folder from a short brief (`TASK.md` with Why, Your call, a blocker exit and the hard-limits block; `EFFORT.txt` with its reason, allowed writes, done criteria). A brief that matches a hard limit is refused; `TASK.md` is linted and a lint error refuses the folder unless `--force` |
| `trefoil guards list \| test \| proposals \| accept NAME` | the guards in force, their examples, drafts from repeated unknown failures |
| `trefoil lint BRIEF_FILE [--folder DIR] [--seat S] [--task-type T]` | brief lint (`seats/LINT.md`); exit 1 on errors |
| `trefoil report [--since TIME \| --all] [--json] [--no-deliver]` | the owner's report, since the previous one (the first covers `[report] first_window_hours`) |
| `trefoil power full --until 2h \| off \| status` | full power after the owner types the confirmation with its one-time code at an interactive terminal (D40); at most `[power] max_hours` ahead |
| `trefoil route explain CATEGORY [--card ID] [--text TEXT]` | lane scores and the next lane, or the hard limit that blocks the card |
| `trefoil method suggest 3d\|video --need key=value...` | production methods scored from measured hardware |
| `trefoil skills suggest BRIEF` | skill files that fit a brief |

### 8.7 Not built yet

- The built-in worker (`trefoil submit` / `trefoil run`) shares reset arithmetic with the governor. Its exhaustion detection still uses lane patterns. Effort, guards, lint, routing and general outcome classification remain outside the worker. It does honour a card's declared slots and locks (`resources`; declared RAM and VRAM amounts are left to the resource-class estimates), puts `owner_authorization` on the first line of the prompt and attaches the `[policy] hard_limits` block.
- `trefoil gov submit` (adding governed work stashed through `PueueClient.add_stashed`) has no command yet.
- Rerouting is a suggestion in the log and the report; nothing resubmits a declined task automatically.
- The governor does not check quota windows at admission; quota comes in through lane holds after an exhausted run, through the planner's tier and through the candidate order (lanes under less quota pressure first).
- The governor does not lint briefs at admission; `trefoil quick` lints what it writes and `trefoil lint` checks any brief. The card-level effort check (`effort.fallback_check`) is separate from D41's lane-level quota settings and remains unwired.
