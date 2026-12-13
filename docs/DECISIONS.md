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

