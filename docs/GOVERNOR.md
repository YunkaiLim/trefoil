# Trefoil v1.1: governor mode, seats, guards

This document adds to `DESIGN.md`. Requirements are in `REQUIREMENTS.md` ("v1.1 owner requirements"), decisions D33-D40 are in `DECISIONS.md`. Section 8 records where the built code differs from the first design, and `docs/examples/governor.toml` is a complete, commented configuration. It was written after the first weeks of running many AI coding and writing jobs on one Windows workstation. Every rule here comes from a failure that happened there.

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
2. **Held means stashed.** A governed group keeps its parallel setting at the lane cap. New work is submitted stashed. The governor enqueues one task per release, so the external queue can never start more than the governor admitted.
3. **One source of truth per fact.** Task state comes from the external queue. Admission reasons and history come from Trefoil's decision log. Trefoil writes nothing into the external queue except release commands and parallel settings for governed groups.
4. **Shadow first.** `trefoil gov shadow` computes and logs every decision without acting. `trefoil gov run` acts. Switching needs no restart of the external queue. Both take `--once`, `--interval S` (default 30) and `--ticks N`; `trefoil gov status` shows the last decision per task and `trefoil gov explain TASK_ID` shows why a task is released, held or skipped right now, without writing anything.
5. **Warm-up.** A task the external queue started less than `warmup_seconds` ago counts as "warming": its expected RAM/VRAM is added to the reading (the load is not visible yet).

### 2.1 Task profile

`profile(task) -> TaskProfile(lane, seat, resources, effort, effort_reason, estimate_minutes, tags, folder)`.

- Lane: `[governor.groups]` maps an external group to a lane.
- Folder: the task directory, found by a configurable regex over the command line (default `--task-dir (\S+)`).
- Effort: `EFFORT.txt` in the folder, else the card front matter, else `effort.tier()` through the planner (section 8.2).
- Resources: `RESOURCES.txt` (one per line) or card field `resources`, else inferred by `[governor.infer]` regex rules over the brief (for example a brief that mentions the engine lock helper needs `engine`).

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
4. **Streak guard**: five submissions in a row with one effort inside 30 minutes are refused unless a reason is given.

**Full power** (`trefoil power full --until 2h`): every lane at its top allowed effort. Owner caps, parallel limits and account caps stay as they are. It requires an explicit confirmation (`--confirm` typed by the user, logged with the time) and ends by itself.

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

`trefoil report` (and a `report_every_minutes` timer in `gov run`) writes a short report: finished, held with reasons, failed with classes, quota left and reset times, suggestions. A configurable hook command can deliver it.

`methods.suggest(kind, need)` probes hardware ceilings (VRAM, RAM, disk, CPU cores) and reads the owner's method table from config to recommend, with reasons, how to make a 3D asset (AI 3D service, manual or pro modeling, local kitbash from existing parts) or a video (code/engine capture, online diffusion, local model).

## 8. As built (v1.1 integration)

The modules above are wired together in `trefoil.wiring` (`build_governor`) and exposed by `trefoil.cli_gov`. Where the code differs from sections 1-7, the code and this section are right.

### 8.1 The tick

`Governor.tick(mode)` reads `pueue status --json` once, then: sets each governed group's parallel to its lane's `max_parallel` (run mode, first tick only; later drift is a note), reads the hardware (CPU averaged by the governor when the backend does not), reads the lock files, profiles every task, hands finished tasks to the outcome handler (8.3), and walks the candidates (Stashed, Queued, or Paused on the governor's behalf in a governed group) by priority, then id. Every hold reason is listed, not only the first: group paused or full, dependencies not `Done (Success)`, `scheduler.cap_reasons`, one release per lane per pass, quota holds, resources and hardware (`resources.check`), and guards. A release is `enqueue` for a stashed task and `start` for a queued or paused one. In run mode a queued task the governor holds is stashed again (`stash_held_queued`). A task paused outside the governor, or stashed with a future `enqueue_at`, is skipped with the reason.

Decisions go to `.trefoil/governor.jsonl` (`at, mode, task, decision, lane, status, via, reasons, notes, taken, group, label`, plus `event: parallel | error | outcome` lines). A decision that has not changed since the last tick is not written again.

### 8.2 Effort in governor mode

A task of a governed group without `EFFORT.txt` or an `effort` in its card gets a tier from `effort.tier` through `planner.plan`: a lane with less than `[effort.planner] low_quota_percent` of its window left lowers a non-critical tier by one, and full power puts it at the lane's top allowed tier (never above an owner cap or the task type's ceiling). Quota windows are filled from the external queue: a lane's usage is the run time of its governed tasks inside the window. In shadow mode the chosen tier and its reasons are a note on the decision. In run mode the governor writes `EFFORT.txt` (and `EFFORT_REASON.txt`) into the task folder just before the release, never over an existing file; a tier it cannot write holds the task. With `write_effort = false` it only reports.

### 8.3 Guards in governor mode

`guard_eval` builds a `guards.GuardContext` per candidate: the brief file, the task folder listing (bounded), a profile from the card front matter (goal, task type, category, time box, model, fallbacks, `allowed_writes` or `ALLOWED_WRITES.txt`, `same_effort_reason`, round ...), the running tasks and free disk, and `REVIEW.json` / `MANIFEST.json` from the folder as records. History holds one `submit` per earlier task of a governed group and one `cancel` per task that ended `Killed`. The context's time is the task's submission time, so `effort-streak` and `restart-same-goal` judge it as submitted and do not flip from tick to tick.

`refuse` becomes **skip** (the task stays stashed; the owner changes the brief or disables the guard), `hold` and an unmet `require:<file>` become **hold**, `warn` is a note, and a guard that raises holds the task. The built-in guards apply to external tasks too, so a brief without a time box is skipped until it has one; list the guards a queue cannot meet in `[guards] disabled`. Besides the guards, a tier that becomes a premium model on the lane (`[effort.lanes.<lane>] premium_from`, `premium_models`) holds the task until the lane's approval file is in its folder.

### 8.4 Finished tasks

Each finished task of a governed group is handled once; `.trefoil/governor_seen.json` remembers which. On the very first run the tasks that are already finished are only marked as seen, so old failures do not hold lanes now. For the others, `failures.classify` reads the exit result from the queue, the last `log_lines` lines of `pueue log` and the final answer from `answer_files` in the task folder (files older than the run are ignored). The decline line of `seats/DECLINE.md` (`DECLINED (<class>): ...`) counts as `declined`. The handling stays on the release side:

| Class | What the governor does |
| --- | --- |
| `quota` | no new starts on the lane until its window ends (else its `cooldown_minutes`, else 15 min); run mode also records the hold in Trefoil's lane holds |
| `declined`, `punted` | the outcome is recorded for routing and a reroute suggestion (`routing.next_lane`) is logged; a hard limit blocks the card in every lane |
| `unknown` | counted; the second sighting writes a guard proposal (`trefoil guards proposals`, `trefoil guards accept NAME`) |
| `lock-timeout`, `transient`, `build-broken`, `time-box`, `content-filter`, `cancelled` | a note saying what to do; dependents of a broken build stay held by their dependency |

A finished task is never restarted or resubmitted by the governor. Outcomes `ok`, `declined`, `punted`, `build-broken`, `time-box` and `unknown` go to `.trefoil/routing.jsonl` (a clean run counts as `passed`); quota, cancellation, lock waits, network errors and content filters say nothing about a lane's work and are not recorded there. Outcome lines in the decision log carry `decision: finished | failed` and `class`, which the report reads.

### 8.5 Differences from sections 5-7

- `failures.classify(exit_result, log_tail, final_text, *, quota_patterns)` takes the final answer too and returns `FailureClass(kind, evidence, reset_hint)`. Kinds add `content-filter` (handling `hold_for_rewording`) and the non-failure `ok`; `unknown` has the handling `propose_guard`.
- `GuardContext` also carries `records` (review record, manifest) and `settings` (the `[guards]` keys), so examples state the settings they need.
- Routing is `routing.next_lane(category, history, candidates, policy, *, card, text)` and returns `RouteDecision(lane, reason, refused, limit, scores)`. Results are `passed`, `failed`, `declined`, `punted` and `limit`; a decline can carry a class (`hard-limit`, `fit`, `capacity`, `rule-conflict`).
- The preflight verdict is `go` or `blocked: <why>`; `GO-WITH-NOTES` and `HOLD` are also read.
- `trefoil report` builds the report from the decision log, the external queue and the quota left, adds a "Modes" section (full power, dated effort caps and their end, lane holds) and delivers it to `[report] dir` plus the optional hook. `gov shadow` and `gov run` do the same every `[report] every_minutes`, and call `FullPower.sweep()` on every loop so the end of full power is logged.
- The pueue client gained one read-only call, `log` (`pueue log ID --json --lines N`), for classifying finished tasks.

### 8.6 Commands

| Command | Does |
| --- | --- |
| `trefoil gov shadow [--once] [--interval S] [--ticks N]` | decide and log; release nothing |
| `trefoil gov run [--once] [--interval S] [--ticks N]` | decide, log and release |
| `trefoil gov status [--limit N] [--json]` | the last record per task, lane holds, full power |
| `trefoil gov explain TASK_ID` | profile, effort, decision, guard hits or finished-task class; writes nothing |
| `trefoil quick BRIEF --area A --lane L --dir D [--dry-run]` | a task folder from a short brief (`TASK.md`, `EFFORT.txt` with its reason, allowed writes, done criteria) |
| `trefoil guards list \| test \| proposals \| accept NAME` | the guards in force, their examples, drafts from repeated unknown failures |
| `trefoil lint BRIEF_FILE [--folder DIR] [--seat S] [--task-type T]` | brief lint (`seats/LINT.md`); exit 1 on errors |
| `trefoil report [--since TIME \| --all] [--json] [--no-deliver]` | the owner's report |
| `trefoil power full --until 2h --confirm "<phrase>" \| off \| status` | full power after the typed confirmation (D40) |
| `trefoil route explain CATEGORY [--card ID] [--text TEXT]` | lane scores and the next lane, or the hard limit that blocks the card |
| `trefoil method suggest 3d\|video --need key=value...` | production methods scored from measured hardware |
| `trefoil skills suggest BRIEF` | skill files that fit a brief |

### 8.7 Not built yet

- The built-in worker (`trefoil submit` / `trefoil run`) does not call the effort, guard, lint, routing or failure modules yet; only governor mode does.
- `trefoil gov submit` (adding governed work stashed through `PueueClient.add_stashed`) has no command yet.
- Rerouting is a suggestion in the log and the report; nothing resubmits a declined task automatically.
- The governor does not check quota windows at admission; quota comes in through lane holds after an exhausted run and through the planner's tier.
