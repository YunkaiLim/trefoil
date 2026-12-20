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
4. **Shadow first.** `trefoil gov shadow` computes and logs every decision without acting; it also says once when queued work sits behind a group parallel above the lane cap, which a daemon restart would start all at once (the restart hazard, 8.15). `trefoil gov run` acts. Switching needs no restart of the external queue. Both take `--once`, `--interval S` (default 30) and `--ticks N`; `trefoil gov status` shows the last decision per task and `trefoil gov explain TASK_ID` shows why a task is released, held or skipped right now, without writing anything.
5. **Warm-up.** A task the external queue started less than `warmup_seconds` ago (0 to 86400) counts as "warming": its expected RAM/VRAM is added to the reading (the load is not visible yet).

### 2.1 Task profile

`profile(task) -> TaskProfile(lane, seat, resources, effort, effort_reason, estimate_minutes, tags, folder)`.

- Lane: `[governor.groups]` maps an external group to a lane.
- Folder: the task directory, found by a configurable regex over the command line; the first capture group that matched is the folder. The default reads `--task-dir "a path with spaces"`, `--task-dir 'quoted'` and `--task-dir bare/path`. A governed task whose command names a folder that does not exist is held with that reason.
- Effort: `EFFORT.txt` in the folder, else the card front matter, else `effort.tier()` through the planner (section 8.2).
- Resources: `RESOURCES.txt` (one per line) or card field `resources`, else inferred by `[governor.infer]` regex rules over the brief (for example a brief that mentions the engine lock helper needs `engine`). Every matching rule adds its resources; an amount (`ram_mb`, `vram_mb`) given more than once takes the larger value, the conservative reading; a config note says so, once per config load (8.1).

## 3. Resources and locks (G6, G7)

A resource is anything with a capacity. Built-in kinds:

| kind | capacity | how it is read |
| --- | --- | --- |
| `slot:<name>` | integer from config (engine 1, browser 1, phone 1, gpu-heavy 1) | running tasks that declared it |
| `ram_mb` | free RAM minus `ram_reserve_mb` | psutil, minus warming estimates |
| `vram_mb` | free VRAM minus `vram_reserve_mb` | nvidia-smi, NVML or rocm-smi ([HARDWARE.md](HARDWARE.md)) |
| `cpu` | `cpu_avg_max` percent over the last N samples | psutil samples kept by the governor |
| `lock:<name>` | 1 | a lock file another process owns (`locks`) |

A task is admissible when every resource it declares fits at the same moment. Tasks with disjoint resource sets run together; that is the "combination" the owner wants (an engine job + a browser job + two text jobs, for example). Locks are read-only for Trefoil: three formats are supported (`pid|owner|iso`, `owner HH:MM`, directory with an `owner` file) and a lock is never removed.

Absolute limits are first class (D34). Percent thresholds stay for compatibility, but a workstation with a 16 GB card that idles at 91 % VRAM needs "used VRAM below 6000 MB for GPU jobs", not "below 90 %".

### 3.1 The gpu-heavy slot counted by use (issue 25, D46)

A task that declared `slot:gpu-heavy` holds one unit of the slot for as long as it runs. A task that closes its engine and goes on with CPU work for hours then keeps GPU jobs waiting for a card nobody uses. The opt-in fix is a declared lock file:

```toml
[lanes.codex]
gpu_lock = "engine.lock"     # the file a task of this lane keeps while it uses the GPU
```

or, for one task, `gpu_lock: work/scene-a/engine.lock` in the front matter of its brief (the card wins over the lane). A relative path is read from the task's working directory, so a lane value names one file per working directory and a card value can name one file per task.

- **Released.** While the file is absent, the running task is not counted in the `gpu-heavy` slot. It still runs, still counts in its lane and group, and still holds every other slot and lock it declared. The task waiting for the slot is then checked like any other GPU task: the VRAM limits use the current reading, so a card that is still full holds it.
- **Re-acquired.** The file is read again on every tick. When it reappears the task counts again. If the governor released another GPU task meanwhile, the slot shows more claims than capacity (`2 of 1 in use`) until one ends; nothing is stopped (D35), and nothing new is released into the slot.
- **Conservative.** The claim is kept unless the file is clearly absent: no `gpu_lock` declared; the task started less than `warmup_seconds` ago or has no start time (it may not have opened the engine yet); the file's folder does not exist or is not a folder (a mistyped path must not free the slot for good); the path cannot be checked. An unsure check is one tick note (`task 7 keeps its gpu-heavy slot: ...`).
- **Record.** A tick note names each claim that is not counted (`task 7 is not counted in the gpu-heavy slot: its gpu_lock file ... is absent`). The notes are written when they change, not on every tick.

The issue's second signal, "the task's process tree holds no GPU memory", is not built: the queue's status gives no process id for a task, and guessing one from command lines could attribute another program's memory to a task. The lock file is the only signal.

### 3.2 Disk growth per task and free space per drive (issue 25, D46)

The disk floor (`disk_free_mb_min`) holds new work when the drive is nearly full, but does not say which task filled it. With `[governor] disk_sample_minutes = 10` the governor measures the task folder of every running task every 10 minutes:

```toml
[governor]
disk_sample_minutes = 10     # 0 (default) = folders are not measured
disk_warn_gb_per_hour = 5    # 0 (default) = no warning
disk_scan_entries = 20000    # directory entries read per folder per sample, at most
```

- **Cost.** One walk per running task per sample, at most `disk_scan_entries` entries each, links not followed. A walk that hit the bound is logged as `partial` and never used for a rate. A task without a task folder is not measured: its working directory is usually shared with every other task.
- **Record.** Each sample is one decision-log line, `event: disk` with `tasks` (`task, start, folder, mb`, and `partial, label, lane` when set). A restarted governor and a one-off `trefoil report` read the sizes back from the log.
- **Growth.** Per running task, between its first and its latest complete size of the current run inside the last hour (or four samples, when those take longer). Folders that shrank or stayed the same are left out.
- **Hold reason.** A hold for free disk space also names the three fastest growers: `free disk 8500 MB is below the 20000 MB minimum (largest disk growth among running tasks: task 12 (bake) grew 3.0 GB in 10 min (18.0 GB/h), now 4.0 GB in work/bake)`.
- **Warning.** A folder growing at `disk_warn_gb_per_hour` or faster is named once per episode: one `disk: ...` line in the tick, one `event: disk_warn` log line, and a mark in the report. It is named again only after it dropped below the rate (or its task ended) and crossed it again; a restart does not repeat it.
- **Report.** `trefoil report` and the periodic report have a "Disk" section: free space for every drive the lanes' paths live on (the working directory and the task folder of each task of a governed group, and the path the disk floor is read at; one line per drive with the lanes that use it), then the growing folders, fastest first. `--json` has the same under `disk`.

Nothing is ever deleted, moved or stopped: this only reads sizes. The disk floor itself still reads one path (`[hardware] disk_path`).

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

`Governor.tick(mode)` reads `pueue status --json` once, then: lowers each governed group's parallel to its lane's `max_parallel` when it is higher or unlimited (run mode, first tick only; a lower limit is the owner's and is left alone unless `[governor] raise_parallel = true`; later drift is a note), reads the hardware (CPU averaged by the governor when the backend does not), reads the lock files (a lock file that cannot be parsed counts as held), restores the lane holds of earlier finished tasks from the decision log (first tick only), profiles every task (one unreadable task folder holds that task, never the tick), hands finished tasks to the outcome handler (8.4), and walks the candidates (Stashed, Queued, or Paused on the governor's behalf in a governed group). The order comes from one `planner.plan` over all candidates: priority, then the lane under less quota pressure, then id. Every hold reason is listed, not only the first: group paused (unless `[governor.groups_paused]` sets the group to `"force-start"`, 8.15) or full, dependencies not `Done (Success)`, `scheduler.cap_reasons`, one release per lane per pass, quota holds, resources and hardware (`resources.check`), and guards. Slots are counted from Running tasks plus the tasks the governor released that have not started yet (warming): a paused task does not run, so it holds no group, lane or named resource slot. A release is `enqueue` for a stashed task and `start` for a queued or paused one; in a paused group set to `"force-start"` a stashed task is started with `start` as well, never enqueued (8.15). The guards of each candidate see the tasks released earlier in the same pass, on any lane, as starting. In run mode a queued task the governor holds **or refuses** is stashed again (`stash_held_queued`), so the queue's own scheduler cannot start it. A task stashed with a future `enqueue_at` is skipped with the reason. A paused task listed in `[governor] paused_by_governor` was admitted before it was paused, so no guard, dependency or brief check runs on it again; it is resumed (`start`) when its group and lane are below their caps and the hardware and locks allow (its memory is already in the reading, so only the thresholds count). Resumes go before every new release: they are assessed first, and while a resumable task waits in a lane nothing new is released into that lane, so the running count never passes the cap once it runs again. It is resumed once; the resumed ids are kept in `.trefoil/governor_resumed.json`, so a later pause (the owner's: the governor never pauses) is respected after a restart too. Every other paused task of a governed group (paused outside the governor, or paused again after its one resume) is left alone, is not counted, and is named in one tick note whenever that set changes; `gov explain` says why. A lock whose owner line names a task's label or folder counts as that task's own only for a paused task being resumed; for a task that never ran, it belongs to someone else.

A task that wants a GPU is held when there is no GPU reading (the probe failed or timed out) while a VRAM limit applies to it; only `[hardware] gpu_probe = "none"` turns that into a note. Each decision notes the model its tier becomes on the lane (`model: ...`); `gov explain` shows it too.

Decisions go to `.trefoil/governor.jsonl` (`at, mode, task, decision, lane, status, via, reasons, notes, taken, group, label`, and `effort` when the task's tier is known, plus `event: parallel | error | outcome | idle | scale | tick | reading | unreleased | restart_hazard` lines). A decision that has not changed since the last tick is not written again. Changed means another action or route, or another set of reason templates: the live values in a reason (amounts in MB, GB, %, C, W, min or s, and counts such as `2 of its 2` or `(1/1 running)`) are masked, so a hold whose free-VRAM number moves by a few MB from tick to tick is written once, with the numbers of the tick that wrote it, and again when a check starts or stops holding (issue 49, D78). Ids, GPU indexes, names and times are kept. Releases are always written. `gov shadow` and `gov run` print a decision by the same rule, its notes included. A tick that writes nothing else writes one `event: tick` line (`at, mode, candidates`), so a reader can tell a quiet governor from one that was not running. Each tick also writes the hardware reading it decided on as one `event: reading` line (`ram_free_mb, ram_total_mb, cpu_percent, cpu_avg_percent`, `gpus` with `index, vram_used_mb, vram_total_mb` each, and `probe_errors` when a probe failed or noted a problem; `missing: true` when there was no reading). The line is skipped while the reading stays within a small step of the last one written (256 MB of free RAM, 5 points of CPU, 256 MB of VRAM on any GPU; any change in probe errors, totals or the set of GPUs counts), so the log stays small and the last `reading` line is the reading in force.

#### Config notes: once per config load (D48)

Some notes describe the config, not a task or a tick:

- two matching `[governor.infer]` rules give the same amount (`ram_mb is given more than once ...`), or a rule's resource cannot be read;
- a governed group's parallel differs from its lane cap (`group X parallel is 5, lane Y cap is 3`);
- no group is governed;
- a check that holds by default is not set in `trefoil.toml` (`note until first seal: ...`, then `hold for sealed requests only: ...`; 8.13, D74), said once a governed brief carries an owner request.

These are **config notes**. `gov run` and `gov shadow` print each one once, as `  config note: ...` under the tick that first met it, and not again while the same config is loaded. A task's own lines keep only what is about that task: its files, its card, its guards.

- A note that first becomes true later (a task that matches two rules arrives on the tenth tick) is printed then.
- When the content of `trefoil.toml` changes while the loop runs, every note is printed once more, after one line saying that the file changed and that the running governor keeps the config it loaded. The loop does not reload the config; restart it to use the new file. Saving the file without changing it prints nothing.
- Each mode keeps its own count, and each start of `gov` is one config load.
- The decision log gets one `event: config_notes` row with the list, written when the list differs from the newest such row: once per load, none when a restart finds the same notes, and an empty list when the notes are gone. `trefoil report --json` gives the newest list as `config_notes`; the Markdown report is unchanged.
- `gov explain ID` prints the config notes that apply to that task, as `config note:` lines.

### 8.2 Effort in governor mode

A task of a governed group without `EFFORT.txt` or an `effort` in its card gets a tier from `effort.tier` through `planner.plan`: a lane with less than `[effort.planner] low_quota_percent` of its window left lowers a non-critical tier by one, and full power puts it at the lane's top allowed tier (never above an owner cap or the task type's ceiling). Quota windows are filled from the external queue: a lane's usage is the run time of its governed tasks inside the window. In shadow mode the chosen tier and its reasons are a note on the decision. In run mode the governor writes `EFFORT.txt` (and `EFFORT_REASON.txt`) into the task folder just before the release, never over an existing file; a tier it cannot write holds the task. With `write_effort = false` it only reports.

### 8.3 Guards in governor mode

`guard_eval` builds a `guards.GuardContext` per candidate: the brief file, the task folder listing (bounded), a profile from the card front matter (goal, task type, category, time box, model, fallbacks, `allowed_writes` or `ALLOWED_WRITES.txt` with the project root, `same_effort_reason`, round ...), the running tasks and free disk, and `REVIEW.json` / `MANIFEST.json` from the folder as records. History holds one `submit` per earlier task of a governed group and one `cancel` per task that ended `Killed`. The context's time is the task's submission time, so `restart-same-goal` judges it as submitted and does not flip from tick to tick. `effort-streak` follows `[guards] effort_streak_at`: `release` (the default) counts the governor's own consecutive releases on the task's lane at the same effort inside `effort_streak_minutes`, read from the decision log of the same mode (run mode counts releases the queue took; resumes are not counted) plus the releases earlier in the same pass, and judges the task at the tick; `submit` leaves the rule to the owner's submit tool, so the governor skips it; `off` turns it off. A card's `same_effort_reason` or a `SAME_EFFORT_OK.txt` in the task folder passes. Finished tasks' folders and old submission times are never counted.

`refuse` becomes **skip** (the task stays stashed, and a queued one is stashed in run mode; the owner changes the brief or disables the guard), `hold` and an unmet `require:<file>` become **hold**, `warn` is a note, and a guard that raises holds the task. The built-in guards apply to external tasks too, so a brief without a time box is skipped until it has one; list the guards a queue cannot meet in `[guards] disabled`. `brief-scope-vs-allowed-writes` reads only path-shaped targets in write contexts and resolves a relative path under the task folder, the project root and each absolute write-list entry (GUARDS.md), so locale lists, extension lists, words with slashes, paths under the task folder and folders named only as context no longer refuse a task. Besides the guards:

- a card whose goal or brief matches a `[policy] hard_limits` pattern, or that a lane declined under a hard limit (`routing.jsonl`), is refused in every lane (`hard-limit [name]: ...`, D39);
- a stated effort (`EFFORT.txt` or the card's `effort`) above the owner's lane cap or the task type's ceiling, or one the lane does not accept, is refused (`effort-cap: ...`); it is not clamped, because the task's launcher reads the stated tier;
- a tier that becomes a premium model on the lane (`[effort.lanes.<lane>] premium_from`, `premium_models`) holds the task until the lane's approval file is in its folder.
- a card whose `done_when` checks need a file outside the task's write list is refused by `brief-scope-vs-allowed-writes` with the path (`the done criteria need proof/run.xml, outside the write list (...)`). The paths of `file_exists`, `file_matches` (not one pinned with `sha256`), `test_report` and `screenshot` are read from the project root, as the gate reads them. Brief lint reports the same before submission (TF08 in `seats/LINT.md`).

The goal used by `duplicate-goal-running` and `restart-same-goal` is the card's `goal`, else the first line under `## Goal`, else the `# ` title, else the front matter's `subject` or `brief`, else the first line that is not the owner's authorization or the verbatim request. The release streak survives a restart because it is read from the decision log. `[effort] streak_limit` and `streak_window_minutes` set the `effort-streak` guard when `[guards] effort_streak` and `effort_streak_minutes` are not set; setting both tables differently is a configuration error.

### 8.4 Finished tasks

Each finished task of a governed group is handled once per mode; `.trefoil/governor_seen.json` (run) and `.trefoil/governor_seen.shadow.json` (shadow) remember which, so a shadow process never uses up an outcome that run mode must act on. On the very first run of a mode the tasks that are already finished are only marked as seen, so old failures do not hold lanes now; lane holds that are still running are restored from the `outcome` rows of the decision log instead, whichever mode wrote them. Shadow mode records nothing for routing and counts nothing for guard proposals. For the others, `failures.classify` reads the exit result from the queue, the last `log_lines` lines of `pueue log` and the final answer from `answer_files` in the task folder, read only inside the run's own time window (see "A run's own files" below). An exit code that `[governor] exit_codes` maps gives its kind first. After a failed exit the class whose matching line comes last in the log wins; a lane's `exhaustion_patterns` match whole words in the log only. After a clean exit the answer counts as a quota or content-filter stop only when it is nothing but the vendor's message. The decline line of `seats/DECLINE.md` (`DECLINED (<class>): ...`) counts as `declined`; an answer that opens by saying the task cannot be done and backs it with technical evidence is `limit`; an executor's preflight verdict `blocked: ...` (or a `NEEDS_LEAD.md` of this run that opens with `blocked:`) is `blocked`; otherwise a done marker whose first non-empty line opens with one of `partial_markers` is `partial`. The handling stays on the release side:

| Class | What the governor does |
| --- | --- |
| `quota` | hold new releases until the vendor reset or local deadline. Run mode persists the hold and can submit one opt-in copy (D41) |
| `declined`, `punted` | the outcome is recorded for routing and a reroute suggestion (`routing.next_lane`, among lanes a governed group runs, never the lane that declined) is logged; with `[routing] reroute = "copy"` (the default) one stashed copy goes to that lane, chosen among every governed lane, local models included (8.13, D50, D51); a hard limit blocks the card in every lane |
| `limit` | recorded for routing as `limit` (the lane is not asked again for the card) and a note to check the evidence; rerouted like a decline only when `[routing] reroute_on` lists `limit` |
| `off-request` | a clean run whose result does not meet the owner's request (8.13, D49): recorded for routing as `failed`, and tasks that wait for it stay held |
| `blocked` | a note for the commander; not recorded for routing (the brief lacked something, not the lane) |
| `partial` | the run says it is only partly done (D76): never counted as delivered and not recorded for routing; tasks that wait for it stay held, as for `off-request`, until a reviewer's `REQUEST_CHECK.md` says `Request check: met` |
| `unknown` | counted; the second sighting writes a guard proposal (`trefoil guards proposals`, `trefoil guards accept NAME`) |
| `lock-timeout`, `transient`, `build-broken`, `time-box`, `content-filter`, `cancelled` | a note saying what to do; dependents of a broken build stay held by their dependency |

The governor leaves the finished record intact. Outcomes `ok`, `declined`, `punted`, `limit`, `build-broken`, `time-box` and `unknown` go to `.trefoil/routing.jsonl` in run mode (a clean run counts as `passed`); quota, cancellation, lock waits, network errors, content filters, stated blockers and partial results say nothing about a lane's work and are not recorded there. Outcome lines in the decision log carry `decision: finished | failed` and `class`, which the report reads: a finished task is listed with the class the governor gave it, so a clean exit whose result is `partial`, `off-request`, `declined` or `blocked` is under "Failed".

#### A run's own files, retries and a wrapper's exit codes (issue 41, D76)

A retry after a quota stop is a new queue task that works in the **same task folder**. So every file the outcome handler reads there counts for a run only when it was last written inside that run's window: the answer files, `NEEDS_LEAD.md`, the executor's `PREFLIGHT.md` and `REQUEST_CHECK.md`. The window runs from the run's start minus `answer_grace_seconds` to its end plus the same, and it is cut at the end of an earlier run and at the start of a later run of the same folder, so the grace never reaches into a neighbouring run. A run with no file in its window has no final answer; it never borrows one from another run of the folder.

Queue tasks of the same folder with the same label are attempts of the same work (Trefoil's own copy suffixes `-rq` and `-rr` are left out; a re-queue copy of an unlabelled task carries that task's id). The outcome notes, `gov explain` and the report link them: `retry of task 12 (quota)`, `retried as task 13 (quota) and task 14 (ok)`. A failed attempt that a later one made good is *superseded*: the report lists it under "Superseded", not under "Failed". A task of the same folder with another label (a review seat, a research task) is other work: it only cuts the window.

Agents often run behind a wrapper that turns the result into an exit code. `exit_codes` maps those codes to existing failure kinds; an unknown kind name, a code that is not a whole number, and `0` are config errors. A mapped code wins over the built-in exit-code rules and the log patterns (for `quota` the reset hint is still read from the log); an unmapped code is classified as before, `unknown` when nothing else matches.

```toml
[governor]
answer_files = ["DONE.txt", "REPORT.md", "NEEDS_LEAD.md"]
answer_grace_seconds = 120                        # default; 0 to 3600
exit_codes = { 10 = "blocked", 20 = "quota" }     # default: none
partial_markers = ["partial", "blocked", "not done"]   # default; [] turns the check off
```

`partial_markers` are read in any case, as a whole word or phrase, on the first non-empty line of each answer file except `NEEDS_LEAD.md` (leading Markdown marks such as `#`, `**` or `>` are skipped): `PARTIAL`, `partial: tests left`, `# Not done` and `BLOCKED` make the run `partial`; `Partially rewrote the parser` does not. `NEEDS_LEAD.md` and the preflight verdict keep their meaning: a `blocked:` there is `blocked`, also when a done marker says partial.

#### Paused runs (issue 46, D76)

Each tick the governor notes the governed tasks it sees paused. The first sighting writes one `event: paused` row (task, lane, label, the run's start, `paused_at`); the first sighting of the same run running again writes one `event: resumed` row with `resumed_at`, `paused_s` and `paused_for` (`2h 0m`). A run that was resumed and finished between two ticks is closed at its end; one killed while paused gets no `resumed` row. The open pauses are read back from the decision log once per mode, so a restart does not report a pause again. The times are the governor's sightings, exact to one tick.

The report lists the pauses on record under "Paused runs", and every answer file a run last wrote between `paused_at` and `resumed_at` as "written while the task was paused, may be stale": what it says (a lock it named, a test it ran) may no longer hold. `gov explain` shows the same for one task.

**Pausing running agents** (no behaviour of its own; the governor never pauses, resumes or kills anything for this):

- prefer stashing queued work over pausing running agents: a stashed task has not started, so it holds nothing;
- a paused agent keeps its memory, its open files and any half-written shared files; code it wrote but did not finish stays live in a shared tree for the whole pause, and another task may build or test on top of it;
- wall-clock time boxes keep counting while a task is paused, so a resumed task may run out of its box early.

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
2. Otherwise it keeps the original group. Where `[governor] order_file` is set, or the original task has an `after` list (8.9), the copy is added stashed with no delay: the lane hold keeps it back until the reset and the governor then admits it like any other task, at its place in the order file (list its `-rq` label there; with `unlisted = "hold"` an unlisted copy stays held) and after its predecessors. Without either, for a future hold end it requests `pueue add --delay <seconds>` using the remaining time rounded up at submission. The outcome note records the UTC deadline. For an elapsed hold it adds a stashed copy without a delay. A delayed copy is scheduled by pueue itself. New holds or resource limits imposed after submission may take effect too late if pueue starts it before the next governor tick.
3. Run mode saves the original ID and completion time in `governor_seen.json` before adding. A state write failure prevents submission. If the process stops between saving and adding, or the add result is uncertain, check the queue manually. The governor avoids a duplicate by making at most one attempt. Use a single run-mode governor per queue. Shadow logs `would re-queue` in its outcome notes and submits nothing.

#### Idle events and refill reports

Both loops watch governed lanes at each successful poll. A lane qualifies with a free group and lane slot (a paused group has none, unless it is set to `"force-start"`, 8.15), available shared-account capacity, no active hold, no known exhausted window and no pending work. Queued, stashed and paused work count as waiting. A partially occupied lane can qualify. A lane without a quota window shows `quota unknown`.

Two more conditions come from the lane scaling and the danger lines. A lane whose scaled cap (8.10) is reached has no free slot, in shadow mode too, where the group's parallel still shows the unscaled value. While a `[report]` memory danger line (8.11) is crossed, no lane counts as idle and every idle episode ends: an idle report asks the owner to refill the queue, the alert says memory is short, and the alert wins. One tick note per danger episode says so (`no lane is reported idle while a memory danger line is crossed (...)`).

The first qualifying poll starts the timer. After **more than** `[report] idle_minutes` (default 10), the loop writes one `event = "idle"` row per lane to `.trefoil/governor.jsonl`. Because pending work disqualifies a lane, an idle event always means that nothing is queued, stashed or paused for it, so the message says what to do: `lane codex idle 10 min, quota unknown, queue empty, refill needed`. A completely empty queue qualifies like a partly busy lane. Losing any condition ends the episode. Each loop keeps its own in-memory timer, so restarting starts observation afresh. Use a continuous loop to monitor idle time.

In run mode a configured `[report] hook` receives one short Markdown report for all newly idle lanes in the tick. The adjacent JSON contains the same events. The path uses `idle-report-*.md` under `[report] dir`. The idle report leaves the periodic cursor alone. Hook and file errors are reported and the loop continues. Shadow logs events without calling hooks. These alerts let the operator refill the queue and never manufacture jobs.

#### Acceptance debt: finished work nobody reviewed (issue 26, D45)

A queue can look healthy while finished tasks pile up unread. `[report] debt_minutes` (default 0, off) sets how long a finished task of a governed group may wait. A task is **accepted** when either holds:

- its task folder has a review marker: a file matching one of `debt_markers` (default `["REVIEWED*.md"]`), last written after the task's run started. A marker left from an earlier round in the same folder does not count;
- the decision log has an outcome row that says so, written at or after the task ended: `{"at": "<ISO time>", "event": "outcome", "task": 12, "accepted": true}`. Any review tool may append that line; Trefoil has no command for it yet.

A finished task that is not accepted more than `debt_minutes` after its end is acceptance debt, whatever its result: a failed task needs someone to look at it too.

| Where | What it shows |
|---|---|
| `gov run`, `gov shadow` | one `event = "debt"` row per task per episode (`task, group, lane, label, end, minutes, result, folder, message`) and one line `unreviewed: task 12 (...)`. The episode ends when the task is accepted or leaves the queue (`pueue clean`); a marker that is deleted starts a new one. A restarted governor reads the log and does not repeat a task. |
| the report hook (run mode) | one short report per tick for the tasks that are new, `debt-report-*.md` with its JSON next to it, under `[report] dir`. Like the idle report, it leaves the periodic cursor alone, and shadow never calls the hook. |
| `trefoil report` and the periodic report | an "Unreviewed" section with every task that is still owed, oldest first, and `unreviewed` in the JSON. |

`debt_repos = ["owner/name", ...]` adds the open pull requests of those repositories that have been open for more than `debt_minutes` to the "Unreviewed" section of the owner report. They are read with one `gh pr list --repo owner/name --state open --json number,title,createdAt,url,isDraft` call per repository, at most 10 seconds each, only when a report is built. When `gh` is missing, the network is down, access is refused or the answer is not the expected JSON, the section gets one line (`open pull requests of owner/name were not read: ...`) and the report is built as usual. Pull requests are not written to the decision log and start no hook report of their own.

Everything here reads: the task list, the task folders, the decision log and `gh pr list`. No task, folder or pull request is changed.

### 8.5 Differences from sections 5-7

- `failures.classify(exit_result, log_tail, final_text, *, quota_patterns, exit_codes)` takes the final answer too and returns `FailureClass(kind, evidence, reset_hint)`. Kinds add `content-filter` (handling `hold_for_rewording`), `limit` and `blocked` (handling `warn`), `partial` (handling `block_dependents`, D76) and the non-failure `ok`; `unknown` has the handling `propose_guard`.
- `GuardContext` also carries `records` (review record, manifest) and `settings` (the `[guards]` keys), so examples state the settings they need.
- Routing is `routing.next_lane(category, history, candidates, policy, *, card, text)` and returns `RouteDecision(lane, reason, refused, limit, scores)`. Results are `passed`, `failed`, `declined`, `punted` and `limit`; a decline can carry a class (`hard-limit`, `fit`, `capacity`, `rule-conflict`).
- The preflight verdict is `go` or `blocked: <why>`; `GO-WITH-NOTES` and `HOLD` are also read.
- `trefoil report` builds the report from the decision log, the external queue and the quota left, adds a "Modes" section (full power, dated effort caps and their end, lane holds) and delivers it to `[report] dir` plus the optional hook. Both governor modes write periodic reports every `[report] every_minutes` and call `FullPower.sweep()` on every loop. Shadow suppresses every delivery hook: the periodic report and the memory alert (8.11) are written as files without running the hook, and the idle and review reports, which exist only for the hook, are not written. A report covers the time since the previous report; with none on record, and for the first report a `gov` loop writes, it covers the last `[report] first_window_hours` (24; never back past the previous report; 0 = everything on record). A "Now" table counts each lane's tasks as running, paused, held (waiting with a reason on record, guard refusals included), stashed (no hold on record), queued and scheduled (stashed with a delay, `pueue add --delay`, that the queue ends by itself later; listed under the table with its time; the column is shown when a lane has one, and the JSON always has it, with a `scheduled` list). A scheduled task is neither held nor waiting: a lane whose only waiting tasks are scheduled is listed as idle with `nothing ready to run: 2 scheduled (next at ...)`, never with `check why they are held` (issue 49); the Markdown lists are capped at `[report] list_limit` lines (30) plus "and N more", while the JSON keeps every entry.
- The pueue client gained one read-only call, `log` (`pueue log ID --json --lines N`), for classifying finished tasks.

### 8.6 Commands

| Command | Does |
| --- | --- |
| `trefoil gov shadow [--once] [--interval S] [--ticks N]` | decide and log; release nothing. `S` is above 0 and at most 86400; NaN and infinity are refused |
| `trefoil gov run [--once] [--interval S] [--ticks N]` | decide, log and release |
| `trefoil gov status [--limit N] [--json]` | the last record per task, lane holds, full power, restart hazards that have not ended (8.15) |
| `trefoil gov status --html FILE [--hours H] [--utc]` | one self-contained HTML page (no network, no script; light and dark): lanes with caps (and scaled caps from `scale` events), running/paused/held/stashed/queued per lane, each held task's reasons, the hardware trend of the last `H` hours (default 6) as inline SVG with the absolute limits, quota windows, dated effort caps, lane holds, full power, the last record and the last report. `FILE` `-` prints it. It reads the queue with `pueue status --json` only. The trend comes from `.trefoil/hardware.jsonl`, where `gov shadow` and `gov run` append one reading per tick (cut back to the last 48 h once it passes 2 MB) |
| `trefoil gov explain TASK_ID [--mode run\|shadow]` | profile, effort, `after` list, whether its group is paused and how it releases (8.15), decision (with "waiting for #N" or "order position k"), guard hits or finished-task class, with the other attempts of the same work and the run's pauses; the config notes of the task and of its group (8.1); the amounts a GPU task is counted with from `[hardware.estimates.gpu-heavy]` when it gives none (`counted at admission with ...`); a disk hold with its fastest growers (3.2); the last line logged for it, event lines too. It decides as shadow would (nothing is released), with the scaled lane caps (8.10) of `--mode`, by default the mode of the newest decision-log line, so next to `gov run` it shows run mode's caps; writes nothing |
| `trefoil gov agreement [--since T] [--window-min N] [--tick-s S] [--json]` | shadow decisions against the queue's real start times (8.8); exit 0 only when ready to take over; reads only. `N` is at most 10080 (a week) and `S` at most 86400; a value that is not a finite number, or a `--since` span further back than the calendar goes, is refused with exit 2 |
| `trefoil quick BRIEF --area A --lane L --dir D [--why W] [--dry-run] [--force]` | a task folder from a short brief (`TASK.md` with Why, Your call, a blocker exit and the hard-limits block; `EFFORT.txt` with its reason, allowed writes, done criteria). A brief that matches a hard limit is refused; `TASK.md` is linted and a lint error refuses the folder unless `--force` |
| `trefoil guards list \| test \| proposals \| accept NAME` | the guards in force, their examples, drafts from repeated unknown failures |
| `trefoil lint BRIEF_FILE [--folder DIR] [--seat S] [--task-type T]` | brief lint (`seats/LINT.md`); exit 1 on errors |
| `trefoil report [--since TIME \| --all] [--json] [--no-deliver]` | the owner's report, since the previous one (the first covers `[report] first_window_hours`) |
| `trefoil power full --until 2h \| off \| status` | full power after the owner types the confirmation with its one-time code at an interactive terminal (D40); at most `[power] max_hours` ahead |
| `trefoil route explain CATEGORY [--card ID] [--text TEXT]` | lane scores and the next lane, or the hard limit that blocks the card |
| `trefoil method suggest 3d\|video --need key=value...` | production methods scored from measured hardware |
| `trefoil skills suggest BRIEF` | skill files that fit a brief |
| `trefoil init --governor [--map GROUP=LANE] [--pueue EXE] [--output FILE]` | a starter `trefoil.toml`: each `pueue status --json` group mapped to a lane the owner confirms at the terminal or with `--map` (an unconfirmed guess stays a commented line; an unmapped group is not governed), absolute RAM, VRAM and CPU limits from one hardware reading with a one-line reason each, and the agent CLIs found on PATH. Reads the queue only; never replaces an existing file. Walk-through: `QUICKSTART-governor.md` |

### 8.7 Not built yet

- The built-in worker (`trefoil submit` / `trefoil run`) shares reset arithmetic with the governor. Its exhaustion detection still uses lane patterns. Effort, guards, lint, routing and general outcome classification remain outside the worker. It does honour a card's declared slots and locks (`resources`; declared RAM and VRAM amounts are left to the resource-class estimates), puts `owner_authorization` on the first line of the prompt and attaches the `[policy] hard_limits` block.
- `trefoil gov submit` (adding governed work stashed through `PueueClient.add_stashed`) has no command yet.
- Burst detection from issue 44 (a tick that sees more starts of one governed group since the previous tick than the lane cap allows, `event: burst`, and a danger alert in run mode) is not built; the restart hazard warning (8.15) is.
- Rerouting copies only a card declined before any work (8.13); every other decline stays a suggestion in the log and the report, as does every decline with `[routing] reroute = "suggest"`.
- The governor does not check quota windows at admission; quota comes in through lane holds after an exhausted run, through the planner's tier and through the candidate order (lanes under less quota pressure first).
- The governor does not run the full brief lint at admission; `trefoil quick` lints what it writes and `trefoil lint` checks any brief. The owner's words check (8.13), which covers TF04, does run at every new release. The built-in worker does not run it. The card-level effort check (`effort.fallback_check`) is separate from D41's lane-level quota settings and remains unwired.

### 8.8 Taking over: shadow-versus-actual agreement

Before `gov run`, run `gov shadow` next to the existing scheduler, then `trefoil gov agreement`. It reads the shadow lines of the decision log and the start times in `pueue status --json` (tasks of governed groups only) and judges two kinds of item:

- **Each task that really started** (`--since` and later). Shadow's latest decision for the task before the start is the one judged (a line stamped up to half a tick after the start still counts, for clocks that differ). Shadow agrees when that decision is `release`, made within one and a half ticks before the start, or a hold only because its lane had already released a task in that pass (it would have gone at the next tick). An earlier `release` does not cover a later hold: when memory ran short between two ticks and shadow held the task, a start after that is judged on the hold. Otherwise it is a *shadow too strict* disagreement with shadow's last reasons. A full group (`group G runs N of its P parallel tasks`), a full lane (`lane L max_parallel N reached`, `lane L scaled cap N reached`) or a full shared account (`account A max_parallel N reached`, counted over the lanes with `account = "A"`) in those reasons is checked against the queue's own start and end times: when a task of that group, lane or account ended after shadow's decision and no later than the start, and fewer tasks than the cap were running at the start, the queue only took a slot that had freed between two ticks. When two tasks start at the same moment in one freed slot, the one with the higher id is the one that broke the cap. That reason is left out (the line says `by the real start a slot had freed`), and the start is judged on the other reasons; with none left, shadow agrees, as it would have released the task at the next tick. A task counts as running from its start to its end, a paused one too, so the count errs on the side of keeping the hold.
- **Each shadow "would release"**: a run of consecutive `release` lines for one task counts once, from its first line (with `--since`, its first line inside the span: a run that began before `--since` and went on after it is judged from there). Shadow agrees when the task really started within `--window-min` minutes (default 10). Otherwise it is a *shadow too loose* disagreement with what really happened: still stashed or queued, started N minutes later, or gone from the queue.

A paused group is judged with `[governor.groups_paused]` (8.15), and the report prints the setting per governed group on its third line. With `"force-start"` a start in that group is judged like any other: a `group G is paused` reason in shadow lines written before the setting is left out (the line says so), and the start is judged on the other reasons those lines list.

Not judged, and not counted: a start with no shadow tick within one and a half ticks of it (shadow was stopped, or the log has a gap), a task shadow never decided on before it started (the queue started it between two ticks), and a release whose window has not ended. Two shadow ticks more than three ticks apart are listed as a missing stretch; a restart shows as one, and decisions logged again after it do not start a new release run. The tick is the median gap between shadow lines from `--since` to now (the whole log when that span has fewer than two lines, so a loop that ran with another `--interval` before `--since` does not set it), or `--tick-s`. The `shadow ticks` count covers the same span as the items: from `--since` (or the start of the log) to now. Logs written before the `tick` heartbeat existed show quiet stretches as gaps, which only leaves more items unjudged.

Agreement is agreements over judged items. A *too strict* disagreement whose reasons include a hard limit (`hard-limit [...]`), a hard cap (lane, account or resource-class `max_parallel`, a lane's scaled cap, `effort-cap`) or a hardware limit (RAM, VRAM, CPU, disk, GPU) means reality broke a limit shadow kept; these are listed first, as "reality was unsafe here". The groups are read from the start of each reason, in the governor's own wording (a guard's `name [action]: ...`, `refused by a guard: ...`, `free RAM ... MB is below ...`, `lane L max_parallel N reached`, `lane L is out of quota until ...`), so a word inside a guard's text or a folder name (`CPU`, `quota`, `folder`) never moves a reason into another group or makes it unsafe; a guard that refused for a hard limit or an effort cap keeps that group. The other disagreements are grouped by reason. Each disagreement ends with `reading: ...`, the last `event: reading` line at or before its moment (free RAM, CPU average, VRAM per GPU, probe errors), so a hardware hold can be checked against what shadow saw; logs from before reading lines leave it out. The last line is the verdict: `ready to take over` only when agreement is at least `[governor] takeover_agreement_min` (default 95) and reality broke no limit; with nothing to compare it is not ready. The exit code is 0 when ready and 1 otherwise, so a script can gate `gov run` on it.

Example (from `tests/fixtures/agreement`, shortened):

```
Shadow vs actual, over the whole decision log (now 2026-01-05T11:00:30.000+00:00)
tick 30 s (measured from the log); a shadow release must be followed by a real start within 10 min
paused groups judged with [governor.groups_paused]: agents = "hold" ("force-start": a paused group holds nothing back, and a start in it is judged like any other)
compared 10: 4 agree, 6 disagree -> agreement 40.0%; not judged 3; shadow ticks 102

Reality was unsafe here (shadow held these for a limit, the queue started them anyway):
  - #4 [codex] at 2026-01-05T10:21:00.000+00:00: shadow said hold: lane codex max_parallel 2 reached; reality: started at ...

Disagreements by reason:
  shadow too loose, still Stashed (1):
    - #5 [codex] at 2026-01-05T10:22:00.000+00:00: shadow would have released it at ...; reality: did not start: still Stashed

verdict: not ready to take over: reality broke a hard cap, a hardware limit or a hard limit 3 times (listed first); agreement 40.0%
```

### 8.9 Release order and `after`

Two owner tools, both read again on every tick, so an edit takes effect at the next tick. Code: `trefoil.ordering`.

**Order file.** `[governor] order_file = "release-order.toml"` (relative to the project root) names a TOML file with `order = [...]`, or a JSON file holding a list or `{"order": [...]}` (example: `docs/examples/release-order.toml`). Entries are queue task ids (`12`, `"12"`, `"#12"`) or names. Listed candidates are considered first, in the file's order. The order only decides who goes first among them: a listed task held for a cap, a lock or the hardware does not stop the next one. Entries for tasks that are not in the queue (done and cleaned, or not submitted yet) are passed over.

The file's `unlisted` key says what happens to a candidate it does not list:

```toml
order = [12, "level-07"]
unlisted = "hold"    # the default: an unlisted task is never released while the file is in use
# unlisted = "after" # released only once no listed task is still stashed or queued, then in its usual order
```

- `"hold"` (the default, also for a bare JSON list): the task is held with `not in the order file (FILE); unlisted tasks are held (unlisted = "hold")`. It never takes a free slot, or a lane's one release of the pass, from a listed task. In run mode a held queued task is stashed again, as for any hold (`stash_held_queued`). With the file removed, the usual order applies again.
- `"after"`: the task is held while any listed task is still stashed or queued and was not released earlier in the same pass (`... released after every listed task, and #N has not started yet`). A listed task that is running, paused or done no longer counts. A listed task that stays held (a lock, a slot) keeps every unlisted task waiting. Once none is waiting, unlisted tasks keep their usual place (priority, quota pressure, id).

With `unlisted = "hold"` and no listed task still stashed or queued, every candidate is held: that is what the rule asks for, and the reason says so (`...; the order file lists nothing that is queued`). Whoever edits the list owns the rule, which is why `unlisted` lives in the order file next to `order` and not in `trefoil.toml` (D42).

**Entries as tables, and a held list (D75).** An entry may also be a table, so the file can say why and after what:

```toml
note = "read top to bottom"   # for the owner; not read
order = [
    { task = 12, why = "the schema first" },
    { task = 13, why = "uses the new schema", after = [12] },
    "docs-refresh",             # plain entries work as before
]
held_why = "held until the owner finishes the play-test"
held = [ { task = 14, why = "waits for the owner's play-test" }, 15 ]
```

- `task` is the id or name. `why` is one line: `gov explain` shows it with the task's place (`order position 2 of 3 (FILE): uses the new schema`), and it is added to every wait the file's `after` causes (`waiting for #12 (Running) (order file FILE: uses the new schema)`), so the report's held list carries it too.
- `after` is the same as the card's `after` (below): the task is not released until each entry finished with success, and a failed one keeps it held. The file's `after` adds to the card's or `AFTER.txt`; cycles across them are refused the same way. `gov explain` notes `order file FILE: after 12`.
- `held` lists tasks the owner keeps back, with the same entries. A held task is never released while it is listed: it is held with `owner held (FILE): <why>`, the entry's `why` or else `held_why`, and nothing else is asked (in run mode a held queued task is stashed again). A name that matches more than one task holds each of them, with a note. A held listed task does not keep unlisted tasks waiting under `unlisted = "after"`. Taking it out of `held` makes it an ordinary listed entry, or an unlisted one.
- `note` (top level or in an entry) is for comments and is not read.

**A release script's JSON, as it is.** A file an existing release script writes can be named as the order file without a converter, so `gov shadow` and `gov agreement` (8.8) can judge ordered work next to that script before run mode. The JSON may use `id` for `task` and `after_done` (one entry, a list, or `null`) for `after`:

```json
{"order": [{"id": 12, "why": "the schema first", "after_done": null},
           {"id": 13, "why": "uses the new schema", "after_done": 12}],
 "held": [{"id": 14, "why": "held until the owner finishes a play-test"}],
 "generated_at": "2026-01-05T12:00:00Z"}
```

Keys Trefoil does not read are left alone in a JSON file, which another tool writes with keys of its own: each is named once in a tick note (`order file FILE: key 'generated_at' is not read ...; it is ignored`), while the file has it. In a TOML file, which the owner writes for Trefoil, an unknown key still fails closed (below), so a typo such as `hled = [...]` cannot quietly release what it meant to hold. A task that only an unread key names is unlisted, so `unlisted = "hold"` still holds it. `gov agreement` counts `owner held` and the file's waits as the release order (`release order or after`).

**A file that cannot be used fails closed (D42).** A file that exists but cannot be read or parsed, or that has an unknown key (TOML; in JSON it is noted, above), an `unlisted` other than `"hold"` or `"after"`, a table entry without one task id or name, a `why` that is not text, an `after` entry that is not an id or a name, or a `held` that is not a list, holds every new release in the governed groups: its rule is unknown, so nothing is released past it. Each candidate is held with `the order file cannot be used: <why>; every new release is held until the file is fixed or removed` (a held queued task is stashed again, as for any hold). The tick notes say so once per episode: at the first tick with the problem, again when the problem changes, and once more when the file can be read again (`order file FILE can be read again; releases follow it`); the episode is kept in memory, so a restarted governor says it once more. A paused task the governor resumes was admitted before and is still resumed. A file that is not there at all is different: it means "no order file", the usual order applies, and one note per episode says so.

**Parking one task.** To keep a single task back without listing everything else, a lead drops a file in its task folder and gives the project a guard rule that holds on it (GUARDS.md, `[[guards.rules]]`):

```toml
[[guards.rules]]
name = "parked-by-lead"
incident = "a task the lead parked for another worker was picked by the scheduler"
action = "hold"
when.files_present = ["HELD_*.txt"]
examples.pass = [{ files = ["TASK.md"] }]
examples.fail = [{ files = ["TASK.md", "HELD_other-worker.txt"] }]
```

The task is held with the rule's name while any `HELD_*.txt` is in its folder, and released at the next tick after the file is removed. A held task takes no slot, so the next candidate goes in its place. `gov explain` shows `order position k of n (file)`.

**`after`.** A task waits for other tasks with an `AFTER.txt` in its task folder (one entry per line; blank lines and `#` comments are ignored, but a line starting `#12` names task 12) or with an `after: [12, "schema-migration"]` field in its card's front matter. `AFTER.txt` wins when both are there. The order file's `after` (above) adds to either. The task is not released until every task it names finished with success:

| Predecessor | Hold reason |
| --- | --- |
| still stashed, queued, running or paused | `waiting for #N (Running)` |
| finished but not with success (failed, killed, dependency failed) | `waiting: #N failed (Done (Failed, exit 1)); it stays held until #N succeeds or leaves its after list` |
| gone from the queue, and never seen succeeding | `waiting for #N: it is not in the queue and no record shows that it succeeded ...` |
| a name that matches no task, or more than one | `after: 'name' names no task ...` / `... names more than one task (#1, #2); use a task id` |

Unlike pueue's own `--after`, a failed predecessor never fails the task on its behalf: the task stays held until the owner reruns the predecessor or edits the list. Tasks seen finishing with success are kept in `.trefoil/governor_succeeded.json` (the newest 5000), so an `after` on a task removed by `pueue clean` still holds after a restart. A paused task the governor resumes was admitted before, so its `after` list is not checked again. A task id the queue reuses for new work is read live and dropped from that record. `gov explain` writes nothing there.

Names resolve to queue tasks by card `id` (front matter), task label or task folder name. A number is always a task id. Tasks whose `after` lists form a cycle are skipped with the cycle spelled out (`after: cycle #1 -> #2 -> #1; none of these is released until ...`); a task waiting on a cycle member is held, waiting for it.

### 8.10 Lane caps that follow free memory: `[lanes.X.scale]`

`max_parallel` is the owner's hard cap. A lane can also give bands that lower it while memory is short (code: `trefoil.scale`):

```toml
[lanes.codex]
max_parallel = 2
scale = [
    { ram_free_mb_below = 12288, cap = 1 },
    { ram_free_mb_at_least = 16384, cap = 2 },
]
```

`[lanes.codex.scale]` with `bands = [...]` is the same, and that table form also takes `raise_after_s` (below). Each band has `cap` and exactly one of `ram_free_mb_below`, `ram_free_mb_at_least`, `vram_free_mb_below` or `vram_free_mb_at_least` (free VRAM is that of the GPU with the least free). A band's cap must be 1 or more and at most the lane's `max_parallel`, which a scaled lane must have. A lane starts at its lowest band cap and only an `*_at_least` band raises it, so bands that are all `*_below`, with a lowest cap under `max_parallel`, are a configuration error: such a lane would stay at that cap however much memory is free.

- **Averaged.** The bands are checked against free RAM and VRAM averaged over the last `[hardware] cpu_samples` readings (default 3, one per tick; with a 30 s tick that is the last 60 s), so one noisy sample does not move the cap. A governor that has just started averages the readings it has so far.
- **Lower fast, raise slow.** A lower cap applies at the tick the average asks for it. A higher cap applies only after the average has asked for it on every tick for `raise_after_s` seconds (default 600, at most 86400; 0 raises at once). A tick where it no longer asks (between bands or below) starts that wait over, and so does a tick without a reading or a restart. A short spike of free memory therefore never raises the cap, while a drop is never delayed.
- **Hysteresis.** When several bands match, the lowest cap wins. When none matches (between bands), the current cap is kept. Before any band has matched, the lane starts at the lowest band cap. A tick without a hardware reading keeps the cap.
- **Admission.** A lane at its scaled cap holds new releases with `lane X scaled cap N reached (...)`, next to the usual `max_parallel` reason.
- **Run mode** sets the mapped queue group's parallel to the cap. A lower cap only stops new starts: running tasks go on, nothing is paused or stopped (D35). The parallel is raised again only where the scaling lowered it, and never above the group's own value from before (an owner's lower limit stays, unless `[governor] raise_parallel = true`). If the owner changes the group's parallel meanwhile, that value counts as the owner's from then on. What the scaling last set and the group's parallel from before it first lowered it are kept per group in `.trefoil/governor_scale.json` (`run_groups`), so a `gov run` restarted while the cap is lowered still raises the group once memory is back; only a parallel that differs from the one the scaling set (changed by hand, or reset by a daemon restart) gives the group back to its owner. A scaled lane's group is left out of the first-tick `max_parallel` adjustment (8.1); the scaling does it.
- **Shadow mode** works out and logs the same caps and holds, and changes nothing in the queue. A scaled lane's group whose parallel is above `max_parallel` (or unlimited) is a config note in shadow mode too (`... (its [lanes.X.scale] cap is never above that)`); a parallel below it is the scaling's own.
- **Record.** Each change is one decision-log line, `event: scale` with the lane, the previous and new cap, `max_parallel`, the reason, the averaged reading and the window it was averaged over (`average_ticks` readings spanning `average_span_s` seconds); a raise also gives how long it waited (`raise_after_s`, and "has been for N s" in the reason). `gov status` shows each scaled lane's current cap and why (`lane_caps` in `--json`); the report lists the changes since the last report under "Lane caps". The current caps are kept per mode in `.trefoil/governor_scale.json`, so a restart between bands keeps the cap it had.

### 8.11 Memory danger alerts

The hardware limits in `[hardware.thresholds]` already stop new releases when memory runs short. A danger line also tells the owner who is using the memory (code: `trefoil.danger`):

```toml
[report]
danger_ram_free_mb = 6000        # free RAM below this
danger_commit_percent = 85       # commit charge at or above this percent of the commit limit
danger_vram_free_mb = 0          # free VRAM (the GPU with the least free) below this; 0 = off
danger_cooldown_minutes = 30
danger_top = 5
```

After each tick of `gov shadow` or `gov run`, a crossed line writes `alert-<time>.md` and `.json` in the report folder. `gov run` then runs the report hook with its path, like a report; a hook that fails makes the loop's exit code 1, as for the other reports. `gov shadow` never runs a delivery hook, so it writes the alert files only (D78). The alert lists:

- each line that was crossed, with the reading;
- the `danger_top` processes by working set (psutil's `rss`, which is the working set on Windows), each with its owner: `task #N` when the process is the queue task's own (its command line holds the task's command or its task folder) or runs under it, `task #N (via lock NAME)` or `lock NAME` when it is the pid in a held lock file, else `unknown`. Command lines are compared without case, `.exe`, quotes, and with `\` read as `/`, so the same task matches on Windows and Linux;
- what Trefoil is doing: how many tasks the last tick held for a hardware limit, and that it does not stop, pause or signal any process (D35);
- what the owner could do: check the named tasks (and stop one themselves if it is stuck), close large processes outside the queue, lower `max_parallel` or add `[lanes.X.scale]` bands (8.10).

There is at most one alert per `danger_cooldown_minutes` (at most 10080, one week) while the danger lasts, and a new crossing inside that time does not alert again. The time of the last alert is kept in `.trefoil/danger_state.json`, so a restart does not repeat it. The process table is read only when an alert is due.

Commit charge: on Linux `Committed_AS` of `CommitLimit` in `/proc/meminfo`; elsewhere RAM in use plus page file in use, of RAM plus page file, from psutil (close to the Windows commit charge). When it cannot be read, that line is not checked.

### 8.12 Tasks that start without a release (issue 28)

The governor only decides for tasks that wait. A task added to a governed group without `--stashed` is `Queued` at once, and the queue's own scheduler starts it the moment the group has a free slot, before any tick sees it. No guard, lock, order file or resource check is asked. On a machine with one engine this put three engine-heavy jobs next to each other.

**Rule for every submit helper: an add into a governed group is stashed, or delayed.**

```
pueue add --stashed --group agents --label upload-retry -- <command>   # waits until the governor releases it
pueue add --delay 3h --group agents -- <command>                       # stashed for three hours; the queue then enqueues it itself
pueue stash 12                                                           # a task that was added queued and has not started
```

Use `--stashed` for everything the governor should check. A delayed add is checked while its delay runs, but at the end of the delay the queue enqueues it by itself and may start it in a free slot before the next tick, so it is right only where that is acceptable (the opt-in quota copy of D41 is such a case). `PueueClient.add_stashed` does the first form from Python.

**What the governor does about a start it did not release (D44).** It reads the start times in `pueue status --json` and its own decision log. A task of a governed group "started without release" when all of these hold:

- its start is later than the first run-mode line in the decision log (before that, the governor was not in charge, and a task that was already running when `gov run` began is never named);
- the log has no run-mode `release` for the task that was carried out (`taken`) at or before the start, and this process did not release it.

A resumed paused task was released before it was paused, so it is not named. A restart in place by the owner (`pueue restart --in-place`) keeps the earlier release and is not detected.

| Where | What it shows |
|---|---|
| `gov run` | one tick note per task, once: `task 7 (label) in group agents (lane codex) started at ... without a governor release: <why>`, and one `event: unreleased` line in the decision log (`task, group, lane, start, why, label`). A restarted governor reads the log and does not repeat it. |
| `trefoil gov agreement` | a "Started without release" section listing the same tasks. It is not part of the agreement percentage or the verdict. |
| `trefoil doctor` | under "Governor": `started without release: none`, or a WARNING with the list, then `external queue, governed groups:` with the task count per status. Trefoil's own job queue is shown apart as `Own jobs:`. Without governed groups the section is absent; when the external queue cannot be read, it says so, with the cause pueue 4 prints on the lines after its bare `Error:` heading. Doctor also reads every table outside the core (`[governor]`, `[report]`, `[resources]`, `[effort]`, `[guards]`, `[seats]`, `[routing]` and the rest) with the loader of the command that uses it, lists each problem on stderr and exits 2; with `[governor]` broken the section says `not checked`. A queue it cannot read is not a configuration problem and leaves the exit code at 0. The optional Antigravity lane hint is left out when a lane's command already runs `agy` (also `agy.cmd` or `agy.bat`). |

`<why>` is one of: the governor never saw the task waiting (added without `--stashed`); a delayed add that the queue enqueued by itself; or the last reasons the governor held or skipped it for, when it had said no and the task started anyway.

The governor does nothing else about such a task. It does not pause, stop, stash or signal it (D35): the owner decides. A running task still counts for the lane cap, the resource classes and the locks of later releases, as every running task does.
### 8.13 The owner's words: sealed, compared at every release, screened at the finish (D49, D50)

A brief handed from one seat or lane to the next carries the owner's request on an `Owner's request, verbatim:` line. Three checks keep those words the owner's, and one setting lets a declined card move on by itself. Code: `trefoil.ownerwords`, `wiring.owner_words_checks`, `FinishedTasks.screen` and `FinishedTasks.reroute`.

**Seal.** `trefoil seal "<the request>"` (or a file) keeps the owner's words in `.trefoil/owner-words.jsonl` with a fingerprint: `sha256:` and 16 hex digits of the text with its whitespace collapsed. Case, punctuation and every word count. `trefoil seal --list` shows them. A seal whose fingerprint does not fit its words is ignored. A brief rendered from a template with `owner_request` names the fingerprint in its front matter (`owner_words: sha256:...`). Sealing is the owner's act: the commander template tells seats to copy the line word for word and never to run `trefoil seal`.

**Compare, at every release.** For each new release (not a resume: a paused task was admitted before) the governor reads the brief's verbatim line, which may run over several lines up to a blank line or a heading, and finds it among the seals:

| Status | When | `[governor] owner_words = "hold"` (the default; unset, see "Until the first seal") |
| --- | --- | --- |
| `ok` | the line is, word for word, a sealed request (the one the front matter names, when it names one) | released as usual |
| `drift` | the line differs from the words the front matter names, or from the closest seal (similarity 0.6 or more); the reason quotes the first change | held |
| `unknown` | the front matter names a fingerprint the owner never sealed | held |
| `unsealed` | the line matches no seal and none is close; also when nothing is sealed yet | held |
| `missing` | `origin: owner` (TF04) or an `owner_words` fingerprint, but no verbatim line | held |

A brief with no verbatim line and no owner origin is not checked. `owner_words = "note"` turns a hold into a note and `"off"` skips the check. A held task is released at the next tick after the brief carries the sealed words. `trefoil lint` reports the same result as `OW01`.

**Until the first seal: an upgrade starts by noting (D74).** `owner_words`, `request_screen`, `handoff_order` (8.14) and `[entropy] check` (CREW.md section 5) hold by default. A setup that upgrades keeps the `trefoil.toml` it had, without these keys, and its briefs may already quote an owner request that was never sealed, or carry `origin: owner`. Holding those would stop work that ran the day before. So while `trefoil.toml` does not set one of these keys, the check holds only a brief whose owner request the owner sealed, and only notes every other one:

| `trefoil.toml` | Nothing sealed yet | After the first `trefoil seal` |
| --- | --- | --- |
| key not set | note, for every brief | hold a brief whose request is sealed: its verbatim line is a seal or a changed copy of one (`drift`), or its front matter names a sealed fingerprint; note the rest |
| key set (`"hold"`, `"note"`, `"off"`, `"strict"`) | as set | as set |

A brief with no verbatim line and no owner origin is not checked in any mode, so it was never held and is not now. The note on a brief that is not held says why (`not held: [governor] owner_words is not set in trefoil.toml and the owner has sealed no request yet ...`). `gov shadow` and `gov run` say once, as a config note, which checks run this way (`note until first seal: [governor] owner_words, ...`; after the first seal `hold for sealed requests only: ...`); `trefoil doctor` says the same under Governor. `trefoil init --governor` writes the three keys and `[entropy] check` set to `"hold"`, so a new setup holds on purpose. Set a key to `"hold"` to hold every brief now. The look check (`[entropy.look]`, CREW.md section 6) needs no such rule: it holds only under a request whose references were sealed with the owner's words.

**Screen, at the finish.** Every seat template asks for a line `Request check: met`, `partly` or `not met` in the report, with one sentence comparing the result with the owner's words, when the brief carries them. A `REQUEST_CHECK.md` written in the task folder after the run started (a review by another seat) wins over the seat's own line. For a clean run of such a brief, `[governor] request_screen`:

- `hold` (default; while the key is not set, only for a brief whose request is sealed, see "Until the first seal" above): `partly` and `not met` make the outcome `failed` with class `off-request`, routing records `failed`, and every task that waits for it (queue dependencies and `after` lists, also once the queue cleaned it away) is held with the verdict as the reason. A report with no verdict is a note.
- `strict`: a report with no verdict is held too.
- `note`: the verdict is a note only. `off`: no screen.

The marks are kept in `.trefoil/governor_off_request.json` (run mode). A `REQUEST_CHECK.md` written after the mark that says `Request check: met` lifts it at the next tick; a reused task id lifts it too. The screen reads words a seat or a reviewer wrote. It cannot judge the work itself; `done_when` and the review still do that.

**Reroute a declined card (D50, D51).** `[routing] reroute` is `"copy"` by default (`"suggest"` only names the next lane in the outcome note). The next lane is chosen by `routing.next_lane` among the category's lanes and, with `[routing] reroute_scope = "all"` (the default), every other enabled lane that a governed group runs, local models included: the category's lanes come first, in their order, then the rest in config order, and the best recent pass rate wins. `"category"` keeps to the category's list. A local model is a lane like any other: a `[lanes.X]` entry (with the `adapter` whose CLI runs it) and a `[governor.groups]` group whose commands start that CLI. Run mode adds one stashed copy of the finished task to a running governed group of that lane, labelled `-rr` (then `-rr2` ...), with the same command and working directory, so the same task folder and brief. It is admitted like any task: guards, the owner's words, the order file (list the `-rr` label there; with `unlisted = "hold"` an unlisted copy stays held). The copy is made only when all of these hold, and otherwise the note says which failed and keeps the suggestion:

- the result is in `[routing] reroute_on` (default `["declined", "punted"]`; `"limit"` may be added);
- `routing.next_lane` found a lane other than the one that declined: a hard-limit decline is never routed (D39), and lanes that declined, punted or reported a limit on the card before are left out;
- the decline is not `rule-conflict` (the brief needs the commander, not another lane);
- the card has fewer than `[routing] max_reroutes` copies (default 2, at most 10), counted from the label;
- the run changed no file in the task folder other than its answer files, `PREFLIGHT.md`, `DONE.txt`, `EFFORT.txt`, `EFFORT_REASON.txt`, `REQUEST_CHECK.md` and `NEEDS_LEAD.md`: the lane declined before doing any work, so the copy does not start from half-done work.

As with D41, the finished original and every running task are left alone (D35), the seen list is saved before the add, and shadow mode only logs `would reroute`. Changing groups does not rewrite a vendor-specific launcher: keep `reroute = "suggest"` where the same command does not work in the target group.

### 8.14 The handoff order and research before the run (D51)

**Owner's words first, then the analysis.** Every brief that carries the owner's words is checked at every new release for its layout (`[governor] handoff_order`, `hold` by default, or `note`, `off`; while the key is not set, it holds only briefs whose request is sealed, 8.13, D74):

1. the `Owner's request, verbatim:` line is the first thing in the brief (after the front matter; blank lines, HTML comments and the owner's own `Owner authorization:` line may stand above it);
2. right after it, before any other section, one `## Analysis from <lane>` section, with text, for each lane in `[governor] analysis_from` (empty by default; for example `["gemini", "claude"]`): that lane's judgment, analysis and breakdown of the request.

So every lane that receives the brief, a sub-agent included, starts from the same words and the same breakdown in the same order. The seats in `analysis_exempt_seats` (default `["commander"]`) write that analysis and need none yet, and a research task (below) only reads. `seats.render(..., {"analyses": {"gemini": "...", "claude": "..."}})` writes the sections in place; the seat templates put the owner's words first. `trefoil lint` reports the same result as `OW02`.

**Research before the run.** With `[governor.research]`, every new task in a governed group waits until one lane has looked for work it can reuse and for points the analysis missed:

```toml
[governor.research]
lane = "gemini"
command = "research-cli --task-dir {task_dir} --prompt-file {request} --out {report} {log_dirs}"
log_dirs = ["logs", "/srv/agent-logs"]   # the folders it may read; nothing else is passed to it
group = ""            # a governed group of that lane; empty: the first running one
mode = "hold"         # hold: the task waits; note: it does not
on_failure = "hold"   # hold | release, once every attempt failed
attempts = 2
attach = true         # put RESEARCH.md into the brief
max_chars = 8000
```

For a stashed or queued task (not a paused one, not a research task), run mode writes `RESEARCH_REQUEST.md` in the task folder (the owner's words first, the brief, the listed folders, what to look for and what to write) and adds one stashed task to the research lane's group, labelled `-rs`, with `command` filled in (`{task_dir}`, `{brief}`, `{request}`, `{report}`, `{log_dirs}`, each quoted). The research task is admitted like any task. Once a `RESEARCH.md` newer than the request is in the folder, whoever wrote it, the governor puts it into the brief inside a marked block (`<!-- trefoil:research begin -->`), right after the owner's words and the analysts' sections, and holds the task for one more tick, so every check reads the brief as it now stands. Then it is released as usual. A research task that ends without the report is tried again up to `attempts` times; after that the task stays held (`on_failure = "hold"`, write `RESEARCH.md` by hand to go on) or is released without it (`"release"`). A changed brief is researched again; the research block itself is not a change. The records are kept in `.trefoil/governor_research.json` (run mode); shadow mode only says what it would add.

While its research task runs in the same folder, the duplicate-goal guard would refuse the task; the research hold is shown instead, with the refusal as a note, and every guard runs again before the release. Trefoil reads no log itself: the folders go to the research lane's command, so what that lane may read is the owner's list in `trefoil.toml`.

### 8.15 Paused groups and the restart hazard (issues 44 and 47, D77)

Two group settings of the queue can start more tasks at once than the lane cap allows, past every check of the governor:

- resuming a paused group (`pueue start --group G`) wakes every **Paused** task of the group at once;
- after a daemon restart or a group resume, the queue's own scheduler starts as many **Queued** tasks of a group as its parallel allows, at once.

**A paused group.** `[governor.groups_paused]` holds the owner's word per governed group. Code: `trefoil.groupwatch`.

```toml
[governor.groups_paused]
heavy = "force-start"   # "hold" (the default): nothing new is released while the queue has the group paused
```

- `"hold"` (the default): a paused group is a hold reason for every new release in it (`group heavy is paused`).
- `"force-start"`: for owners who keep a group paused on purpose and start its tasks one at a time. The paused group is no longer a hold reason. Every other check still applies, counting the group's Running tasks and the tasks the governor released: the lane cap and the scaled cap, the group's parallel, resources and locks, the hardware, the guards, the order file and `after` lists. In run mode a release is `pueue start <id>` for that one task, which pueue 4 allows for a Stashed or Queued task in a paused group; the group stays paused. A Stashed task is started directly and never enqueued first: enqueued, it would wait as a Queued task behind the paused group, which is the restart hazard below. The governor never calls `pueue start --group`, and never resumes a paused task of the group except a task listed in `paused_by_governor`, once (8.1). A held queued task is stashed again, as for any hold. While the group runs, the setting changes nothing (releases are `enqueue`). A paused group set to `"force-start"` with a free slot can be reported idle (8.4).
- A value other than these two, or a group that is not in `[governor.groups]`, is a configuration error.

Each decision in such a group carries a note (``group heavy is paused; groups_paused.heavy = "force-start": released task by task with `pueue start 12`, and the group is never resumed``). `gov explain` and the report (a "Queue groups" section, and `groups.paused` in `--json`) name every governed group the queue has paused, with its setting and the paused tasks a group resume would wake. `trefoil doctor` prints one note per governed group that is paused, set to `"hold"`, and has tasks that started within the last hour, whatever their number: `group heavy is paused but tasks start in it (force-start by another tool?): set groups_paused.heavy = "force-start" if that is intended`. `gov agreement` judges with the setting and prints it (8.8).

**The restart hazard.** A governed group that has more Queued tasks than its lane's `max_parallel`, and a parallel above that cap (or unlimited), is named in one tick note of `gov shadow` and `gov run`:

```
note: restart hazard: group agents has 5 queued tasks and parallel 12 > lane cap 3; a daemon restart or a group resume starts up to 5 at once; fix: stash them (`pueue stash 1 2 3 4 5`) or set the group's parallel to the cap (`pueue parallel --group agents 3`)
```

- **Once per change, not on every tick.** The note comes again when the group's parallel or the cap changes, and a `restart hazard gone: ...` note says when it ends. A count that drops as tasks start is the same hazard. Each change is one `event: restart_hazard` row in the decision log (`group, lane, queued, parallel, cap, message, fix, cleared`); a restarted governor reads the log and does not say it again.
- **Run mode** counts the queue as its own calls of the tick leave it. It lowers a governed group's parallel to the lane cap on its first tick and stashes the queued tasks it holds, so it warns only when it could not (a failed `parallel` call, `stash_held_queued = false`).
- **Elsewhere.** `gov status` shows each hazard that has not ended (`restart_hazards` in `--json`), the report lists the hazards of the queue as it is now in its "Queue groups" section (`groups.restart_hazards`), and `trefoil doctor` prints a WARNING with the fix under "Governor", or `restart hazard: none`.
- The cap is the lane's `max_parallel`; a scaled cap (8.10) moves with free memory and is not used here. A lane without `max_parallel`, or a group whose parallel the queue does not report, is not judged.

The hazard is a warning only, in every mode: nothing is stashed, paused, started or set because of it (D35). The fix is the owner's.
