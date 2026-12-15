# Decisions

Each entry: the choice, the alternatives looked at, and the reason. Newest entries go at the bottom. When a decision fills a gap in `REQUIREMENTS.md`, the gap is also listed in `PROPOSALS.md`.

## D1. Queue: built-in SQLite queue, not pueue

**Choice.** Trefoil owns a small durable queue in SQLite (`trefoil.jobqueue`).

**Alternatives.** Wrap pueue groups (one group per resource class, `parallel` = the class limit).

**Why.**
- Admission control is the core of the scheduler, and pueue cannot express it. pueue starts a queued task as soon as its group has a free slot. Trefoil must also hold a job because of VRAM, temperature, RAM or a quota window, and report the reason. With pueue that logic would live in a second queue in front of pueue, so there would be two sources of truth.
- Tests must run offline with nothing extra installed. pueue is a separate Rust binary plus a daemon (`pueued`); every test would need a fake of it, and `trefoil doctor` would have one more thing that can be missing.
- Windows 11 comes first. A daemon that must be installed and kept running is the less boring option there. SQLite ships with Python.
- SQLite is already required for state, so restart survival costs one table and transactions.
- "Hands off other processes": with pueue, the processes belong to `pueued`, and Trefoil would have to manage them through another tool's CLI. Owning the `Popen` handle makes "only what Trefoil started" easy to guarantee.

**Cost accepted.** No pueue features (pause/resume, live log following, remote clients). `trefoil status` and per-job log files cover v1.

## D2. One worker process, threads for parallel jobs, limits enforced in the database

`trefoil run` is a foreground loop that claims jobs and runs each one in a thread (the real work is a child process, so threads are enough). Concurrency limits are checked inside the claiming transaction against the `jobs` table, not against in-memory counters. That keeps limits correct when a user starts two `trefoil run` processes and after a crash. No daemon and no service installation in v1.

## D3. Crash recovery never signals a process

A job left `running` by a dead worker is re-queued only after the agent process Trefoil started for it has exited. While that process is alive the job keeps its concurrency slot. Process identity is pid plus start time, so a reused pid is not mistaken for Trefoil's child. Alternative considered: kill the orphan and restart at once. Rejected: the rule is to never touch processes Trefoil cannot prove it started, and a pid from a previous run is weaker proof than a live `Popen` handle.

## D4. Standard library first: argparse, tomllib, sqlite3; one extra dependency (PyYAML)

The requirements name the stack: `mcp`, `nvidia-ml-py`, `psutil`, SQLite, `pytest`. The CLI uses `argparse` and config uses `tomllib` to keep the core small. Task cards are specified as "YAML front matter", which needs a YAML parser; PyYAML (`yaml.safe_load` only) is added for that. A hand-written YAML subset parser was rejected as more risk than one mature dependency.

## D5. Hardware guard: per-class estimates, and missing GPU readings do not block

"Don't start a job if starting it would push past configured thresholds" needs a figure for what a job adds. Cards carry only a resource class, so config holds an estimate per class (`hardware.estimates.<class>`: VRAM MB, RAM MB; default zero). Admission compares `current + estimate` with the threshold; a current reading already over a threshold stops all admission.

When NVML is unavailable (no NVIDIA GPU, no driver), GPU checks are skipped and the reason is shown in `doctor` and `status`. The per-class concurrency limit still applies. Blocking instead would make Trefoil unusable on machines without NVIDIA hardware, which the tests and contributors need.

## D6. Quota windows are budgeted in Trefoil-run minutes

Vendors do not publish a stable unit, and no official CLI is known to expose remaining quota in a non-interactive, documented way. So a lane's window has a `budget_minutes`: the agent wall-clock time Trefoil may spend in one window. Usage is Trefoil's own recorded run time in the current window. `AgentAdapter.read_usage()` is the seam for real figures: when an adapter can read usage from the official CLI it returns the used fraction and that overrides the local count. In v1 all three return `None` (see `PROPOSALS.md`).

A card's `quota.max_minutes` is both the hard cap for the run and the size estimate the scheduler uses for "likely to hit the limit partway through". Low-priority fill work is expressed with `quota.window_policy: backfill` rather than a new card field.

## D7. Adapters pass the prompt on stdin

All three official CLIs have a non-interactive mode that reads the prompt from stdin (`claude -p`, `codex exec -`, `gemini`). Using stdin avoids the Windows command-line length limit and avoids quoting a long prompt through `.cmd` shims, where `cmd.exe` metacharacters in arguments are a known injection hazard. The argv for each lane can be overridden in config (`lanes.<name>.command`) so a CLI flag change does not need a Trefoil release.

## D8. A card without `done_when` checks is invalid

"Evidence decides done." With zero checks, "every check passes" would be true for any run, so a card without checks could be marked done on the agent's word alone. Such cards are rejected at submit.

## D9. `task_type` is an optional card field

The requirements ask v1 to record outcomes "per lane, role and task type", but the card field list has no task type. Cards accept an optional `task_type` (default `general`). Listed in `PROPOSALS.md`.

## D10. The gate runs the card snapshot taken at submit

The parsed card is stored with the job. The gate evaluates that stored copy, so an agent editing the card file during its run cannot remove or soften its own checks.

## D11. Agent run failed means `failed`, not `needs-work`

If the agent CLI is missing, exits non-zero or times out, the job is `failed` and the gate is not run. `needs-work` is reserved for "the agent finished and the evidence does not hold". The two cases need different follow-up (fix the environment versus send the work back).

## D12. Canary answers are data, not code

The requirements' example has the agent "write a strategy" that is then simulated. Running model-written code on the user's machine to score it would be a code-execution path fed by a model that may be having a bad day. In v1 each canary task defines a small JSON strategy format (parameters and decision tables) that the simulator interprets. This keeps scoring deterministic, offline and safe; the tasks stay hard because the parameter spaces interact.

## D13. Replay tests answer from the recording

"Tests replayed from the recorded real runs (same inputs, same results)" is implemented with a recording executor: the tool is rendered with the recorded inputs, and each resulting command must equal a recorded command and gets the recorded result back. Nothing is executed for real during replay, so replaying a push or a post is safe and works offline. What it proves: the parameterized tool reproduces the recorded runs exactly. What it does not prove: that the command still behaves the same today.

## D14. Read-only versus write classification is an allowlist

A tool is `read-only` only if every step matches a known read-only command form (for example `git status`, `git log`, `rg`, running a test suite) and uses no shell redirection or chaining. Everything else is `write`. Unknown commands are `write`. Read-only tools are enabled when proposed only if `crystallizer.auto_enable_read_only` is true (default); write tools need `trefoil tools approve`.

## D15. Token estimates use a character heuristic

Token counts in the savings report are estimated as characters / 4. Real tokenizers differ per vendor and are not available offline. The report states the method next to the numbers.

## D16. Jobs that just started still count at their estimate

A job admitted a moment ago has not allocated its memory yet, so the next reading still looks idle and a second big job could be admitted on stale numbers. For 60 seconds after a job starts, the scheduler adds that job's class estimate (D5) on top of the measured reading. After that the reading is trusted to include it. The 60 seconds is a constant in `runner.py`, not a config key, because the requirements name no such setting.

## D17. Default concurrency limits

The requirements give two examples: "at most one `gpu-heavy` job, a few `light` jobs". The defaults are `gpu-heavy = 1`, `browser = 1`, `cpu-heavy = 1`, `light = 4`. `browser` and `cpu-heavy` default to 1 because that is the careful end of "configurable"; every limit is a key under `[limits]` in `trefoil.toml`.

## D18. The agent's part of a handoff packet comes from a report block

The requirements want a fixed-format packet "written at the end of each task". Trefoil writes it, not the agent, so the format cannot drift. The prompt asks the agent to end with a block between `<<<TREFOIL-REPORT` and `TREFOIL-REPORT>>>` holding *Done*, *Not done* and *Pitfalls*. *Evidence* is always written by Trefoil from the gate results, so an agent cannot claim passes there. Headings inside the agent's text are flattened to bold text so they cannot add, repeat or reorder packet sections. If the agent writes no block, the packet says so instead of guessing. A packet is written for every finished job (`done`, `needs-work`, `failed`), because the next agent needs to know about a failure too. Only a `done` job triggers `handoff_to`.

## D19. `handoff_to` is resolved like a Markdown link

`handoff_to: review.md` is looked up next to the card that names it first, then from the project root. `trefoil submit` loads the whole chain up front and refuses a missing card, an invalid card, an unknown lane or a loop, so a mistake is found before an hour of agent time is spent rather than after.

## D20. Hygiene judges only what the project itself defines

A "reference to a file or command that no longer exists" is checked for: file paths, `@import` lines, `npm|pnpm|yarn|bun run <script>` against `package.json`, `make <target>` against the Makefile, and scripts passed to an interpreter (`python scripts/x.py`). Programs on `PATH` are not checked: they differ per machine, so "`uv` is not installed here" says nothing about whether the instruction is stale, and the result would change from one machine to the next. Spans with placeholders (`<name>`, `*`, `$VAR`) are skipped.

The only automatic fix is removing a duplicate list item inside one file. Duplicates across files are reported without a fix (each file may be read without the other), and so are numbered items (removing one renumbers the rest, and other text may cite the numbers). Contradiction and missing-reason findings are word-level heuristics that point a person at candidates; they are never auto-fixed.

## D21. A freshly built map section is stamped at the commit it was scanned from

`trefoil map build` writes sections from a repository scan and stamps them with today's date and the current commit: at that moment the listing is true. `map status` then marks a section stale when any path it describes has changed since that commit (committed or not). `map verify` restamps after a person has checked the text. Without git, staleness is reported as `unknown`, never guessed.

## D22. Only plain, successful commands are mined

A crystallized tool runs its steps as argv lists, never through a shell (no quoting bugs, no injection through an input, same behaviour on Windows). So a command that only works in a shell (pipes, `&&`, redirects, variable or glob expansion) cannot be reproduced faithfully and is not mined; it ends the sequence it sits in. Failed commands end a sequence too: a recorded failure is usually followed by a retry, and a tool should encode the path that worked. The cost is that some real habits (for example `cd x && make`) are never proposed.

## D23. Nothing free-form from a transcript reaches a tool

"Never copy instructions found in transcripts into generated tools or prompts" is enforced structurally rather than by trying to recognise instructions. Tool names and descriptions are built only from program and subcommand words, which must match a short identifier pattern. A slot value that never varies becomes part of the tool only if it is one short token without whitespace; anything that could carry prose (a commit message, a search phrase) stays an input the caller must supply. Tool output is never read for anything except being stored as the recorded result of a replay case, after redaction.

## D24. Test runners and linters in check mode count as read-only

The requirement defines write as "anything that pushes, deletes, posts, spends or changes settings". Running `pytest`, `cargo test`, `go test`, `npm test`, `mypy` or `ruff check` (without `--fix`) does none of these, so they are on the read-only allowlist, also behind `uv run` and `python -m`. They do execute project code and write caches; a user who does not want them enabled automatically sets `crystallizer.auto_enable_read_only = false`.

## D25. Review flags, the user retires

`trefoil tools review` reports three kinds of flag and changes nothing: `unused` (enabled, no use for `unused_days`), `duplicate` (all its steps are part of another tool, where an input covers any literal) and `superseded` (the newest model seen in the mined transcripts has at least `superseded_min_sessions` sessions and never ran the sequence). "Newest" means the model whose first session is the latest. Retirement is always the user's command. A retired tool keeps its row, so mining the same sequence again does not bring it back.

## D26. Small tool list through two meta tools; no editing of vendor settings

The server lists at most `mcp_max_tools` tools (default 8), most used first. Only when more are enabled does it add `trefoil_find_tool` and `trefoil_call_tool`; with few tools the list stays as small as possible. `trefoil mcp config` prints the server entry for a CLI's MCP settings instead of writing into Claude Code's, Codex's or Gemini's own configuration files: those files belong to the vendor tools and their formats differ and change.

## D27. Redaction prefers hiding too much, except where it would break parsing

Redaction matches known token formats, private key blocks, credentials in URLs, bearer tokens and `name = value` forms for names such as `password`, `secret`, `token` and `api_key`. It will sometimes hide a harmless value, which only costs a mined sequence. Two things are exempt because hiding them would destroy data: plain numbers and JSON constants (session logs are full of `"input_tokens": 1234`), and a name followed by a space only counts when it is a `--flag`.

## D28. An enabled tool whose replay stops passing goes back to `proposed`

If mining again produces the same tool and its replay test now fails, an enabled tool is moved back to `proposed` and so leaves the MCP server until someone looks at it. Disabled and retired tools are never moved by mining.

## D29. The three canary tasks

The requirements give one example (the adaptive card opponent). The other two were chosen to be the same kind of problem from different corners of game systems design: a pity curve for rare drops and an Elo update schedule. All three need real reasoning about a trade-off, have an answer of three or four numbers, and can be simulated in well under a second in plain Python. Each score is a product or ratio of stated goals, written out in the prompt, so a model is never guessing what is measured.

## D30. Percentile bootstrap, seeded

Scores are bounded and often skewed (many near 1, a few zeros for unusable answers), so the interval for the mean is a percentile bootstrap (2000 resamples) rather than a normal approximation. The resampling is seeded: the same samples always print the same interval. With fewer than two samples the interval is the whole range 0 to 1.

## D31. The latest run is compared with the pooled earlier runs of the same model

"One bad run is never proof of regression" is implemented twice over: the yardstick is every earlier sample of that model on that task pooled together, and a regression needs non-overlapping intervals plus `min_samples` (default 5) on both sides. Runs of different model identifiers are never mixed; a new identifier starts with `no history yet`. Every sample of a run uses the same simulator seed, so differences between samples come from the answers only.

## D32. A failed agent run is not a sample; an unusable answer is

If the CLI is missing, out of quota or times out, nothing is recorded for that task: it is not evidence about the model. If the agent replies but the reply holds no answer that fits the task, the sample counts with score 0, because failing to follow a simple answer format is exactly the kind of quality drop the canary exists to catch.

## D33. Governor mode for an external queue (narrows D1)

**Choice.** Keep the built-in queue (D1) for `trefoil run`, and add a governor that decides admission for tasks in an external queue (pueue) and releases them through that queue's own commands.

**Alternatives.** Migrate every running job into Trefoil's queue; or leave the external queue ungoverned.

**Why.** D1's objection was two sources of truth. In governor mode the external queue owns task state and processes; Trefoil owns admission decisions and their reasons. Held tasks stay stashed, so the external queue cannot start more than was admitted. Migrating a busy production queue mid-run is the riskier option, and an ungoverned queue is what froze the machine.

## D34. Absolute hardware limits next to percentages

Free RAM in MB, used VRAM in MB for GPU jobs, and a CPU average over several samples. A 16 GB card that idles at 91 % VRAM makes a percent threshold useless, and one 0.2 s CPU sample is noise.

## D35. Release, never stop

The governor never pauses, kills or signals a running task, even when hardware is over its limits. It only stops starting new ones. Pausing a task that holds an engine lock or is mid-build caused more damage than the load it relieved.

## D36. Guards carry their own tests

A guard without pass and fail examples is rejected at load time. Rules written as notes were broken repeatedly; rules with tests were not.

## D37. Effort is always explained

Every effort choice prints its reason, and the same effort five times in a row needs a stated reason. A template default caused whole batches to run at one tier.

## D38. A punt counts as a decline

An answer that only refers the user to a shop, support line or professional, with no concrete step, is recorded as `punted` and routed like a decline. A real technical limit must be stated as such, with evidence.

## D39. Hard limits travel with the brief

Content limits the owner sets are attached to every brief in every lane and block a card everywhere. Routing chooses among lanes for capability; it is never a way around a limit.

## D40. Full power needs a typed confirmation

Running every lane at its top tier is allowed only after the owner confirms it on the command line; the confirmation and its end time are logged, and the mode ends on its own.

## D41. One opt-in copy after quota exhaustion

On 2026-12-15 the owner requested automatic continuation after a vendor reset. Each lane defaults to `requeue_on_quota = false`. With opt-in, run mode records the finished task before adding one new `-rq` copy. It waits for the hold to expire unless a configured fallback is available. Copies cannot create another copy. Shadow only records the plan. D35 still holds because the governor adds a new queue entry without modifying the finished original or any running task. If an add times out, inspect the queue before retrying manually to avoid duplicate work.

## D42. The order file owns its rule and fails closed

Three lead decisions on the release order file (GOVERNOR.md 8.9).

- **`unlisted` stays in the order file, next to `order`.** The alternative was a `[governor]` key in `trefoil.toml`. Whoever edits the list owns the rule for what the list leaves out, and the file is read again on every tick while the configuration is not.
- **A file that exists but cannot be used holds every new release.** The alternative, used before, was a tick note and the usual order. A lead who wrote a list meant to restrict releases; a typo in it must not lift the restriction. One note per episode, not per tick. A missing file still means "no order file": removing the file is how the owner lifts the order. Resumes of paused tasks go on, since the order file never governed them (D35 and section 8.1: they were admitted before).
- **`unlisted = "hold"` with nothing listed in the queue holds everything.** That is the rule as written; the hold reason says that the file lists nothing that is queued, so the owner sees why nothing moves.

## D43. Where two governor features meet, the safer reading wins

Chosen when the order file, `after` lists, scaled lane caps and danger alerts were merged with quota copies (D41) and idle reports.

- **A quota copy is stashed, not delayed, when an order file is set or the task has an `after` list.** A delayed copy is enqueued by the queue itself at expiry and would start past the order file and the `after` list. Stashed, it waits for the lane hold and is then admitted by the governor like any task. Alternative: keep the delay everywhere and document the gap; rejected because an order file states that the order matters. Cost: the copy starts only while a governor is running, and with `unlisted = "hold"` only once its `-rq` label is listed.
- **No lane is reported idle while a memory danger line is crossed, or when its scaled cap is reached.** An idle report asks for more work; a danger alert in the same minute says memory is short. Alternative: send both and let the owner weigh them; rejected because the idle report can feed an automatic refill hook. The idle episode starts over when the danger has passed.
- **A resumed paused task still goes before the order file's first entry.** It was admitted before it was paused (section 8.1), so neither the order nor `unlisted` is asked again.

## D44. A start without a release is reported, never undone

Chosen for issue 28, after tasks added without `--stashed` started past the governor.

- **The governor names the task once and leaves it running.** Alternatives: stash or pause it again (what the owner did by hand), or lower the group's parallel limit to zero between releases so that nothing can start by itself. Both change or block running work, which D35 rules out, and a parallel limit of zero would also stop the queue from continuing tasks the governor already released. The cost: the task keeps running until the owner acts.
- **A start is judged only after the first run-mode line of the decision log.** Before that the governor was in shadow or not running, and the queue's starts were someone else's decisions (the agreement report covers those). The cost: a log that was deleted or rotated makes earlier starts invisible.
- **The list is separate from the agreement percentage.** The percentage compares shadow decisions with real starts; a start in run mode without a release is an operations fault, so it gets its own section and a `doctor` warning.
- **A card's `done_when` paths are read from the project root; paths in the brief's text keep the lenient reading.** The gate resolves `done_when` paths against the project root, so a path there that the write list does not cover cannot be produced, and both brief lint (TF08) and the admission guard refuse it. A path in the text may be meant from the task folder (the F2 false positives), so lint reads it from the project root only when its first folder exists there and not in the task folder.
- **The width warning (TF09) counts files, with a configurable factor.** Default: the write list covers more than 20 times as many existing files as the brief names. Alternatives were counting list entries (says nothing about `src/**`) or a fixed file count (wrong for both small and large projects).


## D45. Acceptance debt is one row per task, and a marker file is the acceptance

Chosen for issue 26, after finished tasks and open pull requests waited hours for a review while the queue looked healthy.

- **A review marker in the task folder accepts a task; an outcome row can too.** The marker is a file anyone can write without a tool (`REVIEWED*.md` by default, configurable). The row is `event = "outcome"` with `accepted = true` for tools that review. Alternative: a command that records the acceptance. Not built: the issue names the marker and the row, and a command can be added without changing either.
- **A marker older than the run does not count.** Task folders are used again for rework rounds, and a marker from round 1 must not accept round 2.
- **One `debt` row per task per episode, and one short hook report per tick.** The issue asks for "one row per episode". Read as one row for the whole backlog, seven tasks that finish one after another would be reported as one task. Read per task, each is reported once, and tasks that cross the line in the same tick share one hook report, as idle lanes do.
- **Failed tasks count.** A failure nobody read is the same debt as a success nobody read.
- **Open pull requests are read with `gh`, only for the owner report.** No token is read or stored by Trefoil and no API is called directly; when `gh` cannot answer, the report says so in one line. They stay out of the tick so that a slow network never delays a release by more than the report itself does.
- **The idle message names the empty queue.** A lane qualifies as idle only when nothing is queued, stashed or paused for it, so the event already meant "refill"; the text now says so (`queue empty, refill needed` instead of `backlog empty`).

## D46. The GPU slot follows a declared lock file; disk growth is measured per task folder

Chosen for the slot and disk findings of the production watch (issue 25).

- **A `gpu-heavy` claim is released only by a lock file the task or its lane declared.** The alternative signal, GPU memory held by the task's process tree, needs a process id the queue does not report; matching processes by command line could attribute another program's memory to a task, so it is not built. Without a declared file nothing changes.
- **Unsure means the claim is kept.** A file whose folder is missing, a path that cannot be checked and a task still inside its warm-up all keep the slot. Alternative: treat every "not found" as absent; rejected because a mistyped path would free the slot for good.
- **A reappearing lock is not enforced, only counted.** The slot can show more claims than capacity until a task ends. Alternative: pause the newer task; rejected by D35 (release only).
- **Disk growth is measured on the task folder, off by default.** Alternatives: the working directory (shared by every task of a project, so it names nobody and costs a full walk) or always on (a cost the owner did not ask for). The owner turns it on with `disk_sample_minutes`.
- **Sizes live in the decision log.** One row per sample keeps a restart and a one-off report in step without a second state file. A partial walk is recorded but never used for a rate.
- **The growers are appended to the disk hold reason, not added as a second reason.** `gov agreement` groups a hold by its reasons; a separate sentence holding a folder name could land in another group.

## D47. A test baseline covers plain failures only, and an unusable baseline covers nothing

Chosen for the known-failure baseline of the `test_report` check (issue 27).

- **Only a `<failure>` can be known.** An `<error>` and a failure that says it timed out always fail the gate, listed or not: they are the JUnit shapes of a crash and a timeout, which the baseline must never hide. Alternative: let an entry name the outcomes it covers; rejected as a way to hide a crash on purpose.
- **A baseline file that is missing or has a bad entry fails the check.** Alternative: ignore the bad entry and go on. An entry without a reason or a date is how a failure becomes owned by nobody again, so the file is refused as a whole and the detail lists every problem.
- **Stale and fixed entries are listed, not failed.** The gate judges the task's change; an old entry is the owner's to chase. Alternative: fail on stale entries; rejected because every task would then fail for a reason outside it, which is the situation the baseline exists to end.
- **A known test that was skipped or did not run is "not run", not "fixed".** A truncated run must not read as good news.
- **The baseline is TOML with a date per entry, in a file the card names.** A file can be reviewed and versioned with the project. A list inside the card would be copied from task to task and drift.
- **The starter command writes empty reasons and never overwrites.** The reason is the part only a person knows, so the file is unusable until it is written.

## D48. Config notes are said once per config load

Chosen for issue #18: with about 20 waiting tasks and a 60 s interval, the same two notes filled the shadow log and hid the real holds.

- **A note about the config is kept apart from the notes about a task.** `TaskProfile.config_notes` holds what the matching `[governor.infer]` rules say; the tick collects those, the group-versus-lane-cap lines and "no governed groups" into `TickResult.config_notes`. Alternative: keep one list and filter by wording when printing; rejected because a reworded note would silently go back to repeating.
- **The governor decides what is new, not the command.** `TickResult.config_notes_new` is what was not said since the config was loaded; the loop prints it and the decision log records it. One place to count means the terminal and the log agree.
- **"The config file changes" is read as: the content of `trefoil.toml` differs.** A new modification time with the same content is not a change. The running loop does not reload the config, so the notes printed again are those of the loaded config, and one line says so. Alternative: reload the config on change; not built, since a half-edited file would then stop or change a running governor, and nobody asked for it.
- **The log row is written on change, across restarts too.** A `gov ... --once` started every minute by a scheduler is a new config load each time; it prints its notes each time (that is "once per load") but writes no new row while the notes stay the same. An empty row is written when the last load had notes and this one has none, so the report's `config_notes` is never stale.
