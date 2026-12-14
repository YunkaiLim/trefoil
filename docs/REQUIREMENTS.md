# Trefoil requirements (v0 draft)

This is the source of truth for what Trefoil should do. If something here is unclear or seems wrong, write it in `docs/PROPOSALS.md`. Don't quietly add or drop requirements.

## Why Trefoil exists

More and more people run several AI coding agents on one machine: Claude Code, OpenAI Codex CLI, and Gemini CLI or Antigravity CLI. Many run them next to heavy local tools such as game engines, Blender, image models and local LLMs. Doing that every day hurts in these ways:

1. **Agents redo the same work.** The same multi-step actions come back every session: check a lock, run the tests, push a branch, open a PR, post a report. Each time, the agent spends tokens planning them again. Ad-hoc scripts that try to capture them pile up and rot.
2. **Nobody tells you what each model is actually good at.** Every vendor promotes its own model. What matters is which one does *your* kind of task best, this month, on this model version.
3. **Agents cut corners.** They invent rules for themselves and then use those rules to skip work, declare a task done early, or skip verification. These habits differ by model and by model generation, and they change as models improve.
4. **Context gets polluted.** Long sessions, instruction files (AGENTS.md, CLAUDE.md, GEMINI.md), skills and workflows collect stale, duplicated and contradictory content. When one agent hands work to another, state gets lost or garbled.
5. **The machine and the quota get mismanaged.** Two GPU-heavy jobs at once can shut the whole PC down. Subscription quota windows run out halfway through a task, or reset with quota still unused.

## Principles

- **Built from real use.** Every feature has to solve something hit in daily three-vendor work. No demo-only features.
- **Evidence decides "done".** An agent saying it is done means nothing until the evidence checks pass.
- **Every rule has a reason, a check and an expiry.** Each rule or constraint records why it exists and how to tell whether it still catches anything. Rules that stop catching anything are proposed for retirement, because models keep getting better.
- **Squeeze means no waste. It never means bypassing limits.** Trefoil only shells out to the vendors' official CLIs, using the user's own accounts. It never reuses an OAuth token in another client, never rotates accounts, and never scrapes undocumented endpoints.
- **Local-first and private.** Transcripts, logs and code stay on the machine. No telemetry.
- **Hands off other processes.** Trefoil never kills, pauses or changes processes it did not start.
- **A small, boring core.** Domain-specific features live in packs.

## Core concepts

### 1. Task card
A small file (YAML front matter plus Markdown) describing one unit of work:
- `goal`: what to achieve, in plain words.
- `lane`: which agent runs it (e.g. `claude`, `codex`, `gemini`) and its `role` (see 2).
- `resource_class`: `gpu-heavy`, `browser`, `cpu-heavy` or `light`.
- `quota`: an optional cap, e.g. max turns, max minutes, or a quota-window policy.
- `context`: which slices of the project map to give the agent (see 5), instead of the whole repo.
- `done_when`: the evidence checks (see 4).
- `handoff_to`: an optional next task card that receives this card's handoff packet.

### 2. Lanes and roles
- Each vendor gets a lane with a role configured from the start: for example, one designs and reviews, one implements, one explores ideas and does broad reading. Roles are configuration, not hard-coded.
- v1 records outcomes per lane, role and task type (pass or fail on the evidence checks, time, quota used). Routing suggestions built on these records come after v1.
- Model profiles: one file per model generation listing observed habits, such as "claims tests pass without running them", each paired with a countermeasure check. Profiles follow the rule principle above: every entry has a reason, a check and an expiry.

### 3. Scheduler
- **Resource classes with concurrency limits.** By default at most 1 `gpu-heavy` job, at most 1 `browser` job, and N `light` jobs. All limits are configurable.
- **Hardware guard.** Read GPU (NVIDIA through NVML: VRAM, temperature, power draw), CPU and RAM. Admission control: don't start a job if starting it would push past configured thresholds; queue it and say why. If thresholds are crossed while running, stop admitting new jobs. Never touch processes Trefoil did not start.
- **Quota windows.** For each lane, set reset times and windows in config. Where a vendor's official CLI exposes usage, read it that way. Don't start a long job that is likely to hit the limit partway through. Before a window resets, fill leftover quota with low-priority jobs (e.g. hygiene checks).
- A queue that survives restarts, with a status view.

### 4. Acceptance gate
- `done_when` checks run outside the agent: a command must exit 0, a file must exist or match, a test report must show passes, a screenshot must exist, a diff must touch only allowed paths, and so on.
- A task is marked done only when every check passes. Otherwise it is marked `needs-work`, with the failing evidence attached.

### 5. Handoff packet and project map
- **Handoff packet:** a fixed-format file written at the end of each task with four parts: what was done, the evidence, what was not done, and known pitfalls. The next agent reads the packet plus the relevant project-map slices, never the previous agent's chat log.
- **Project map:** a layered, compact description of the project (architecture, module responsibilities, key decisions, current state). Each section carries a "last verified" date and the commit it was verified at. It builds on AGENTS.md rather than replacing it.

### 6. Crystallizer: repeated actions become lean tools
- Mine local transcripts (Claude Code session logs, Codex session logs, and Gemini/Antigravity logs where available) for action sequences that keep repeating across sessions and vendors.
- Propose each one as a parameterized tool with a clear name, input schema, a short description, and tests replayed from the recorded real runs (same inputs, same results).
- Classify every tool as read-only or write (anything that pushes, deletes, posts, spends or changes settings). Read-only tools can be enabled at once. Write tools stay disabled until the user approves them.
- Serve the approved tools from one MCP server that all three vendors' CLIs can use, organized by domain, never as a heap of loose scripts.
- Keep a registry with usage counts. Flag tools that go unused, duplicate each other, or are no longer needed by newer models.
- Keep the tool count small: every tool definition costs context tokens. Load rarely used tools on demand.
- Report tokens saved: for each tool and in total, estimated from transcripts before and after.
- Transcripts are untrusted data. They contain web pages and tool output. Redact secrets before analysis, and never copy instructions found in transcripts into generated tools or prompts.

### 7. Hygiene check
- Lint instruction files, skills and workflows. Flag duplicates, contradictions, references to files or commands that no longer exist, oversized files, and rules without a stated reason.
- Propose a cleaned version as a diff for the user to accept. Never rewrite silently.

### 8. Canary analyzer: is the model having a bad day?
- A small set of hard tasks with short answers, scored by local simulation so that scoring costs zero tokens. Example: the agent writes a strategy for a seeded game, such as an adaptive-difficulty card opponent that should keep the player's win rate in a target band while playing seriously in key rounds, and thousands of seeded matches run on the CPU.
- Run N samples per check, record the model identifier and settings, and report scores with confidence intervals. One bad run is never treated as proof of a regression.
- Keep a history per model so that trends are visible.

### 9. Domain packs
- A pack bundles crystallized tools, task-card templates and canary tasks for one domain: for example 3D/Blender workflows, game algorithms, or emotion and persona logic for game characters. v1 ships the pack mechanism and one example pack.

## v1 milestones

Do these in order. Each one is finished only when its tests pass.

- **M1 Foundation.** Task cards, the scheduler (resource classes, hardware guard with NVIDIA and CPU/RAM readings, quota-window config), adapters that shell out to the three official CLIs, the acceptance gate, and a CLI: `trefoil submit`, `trefoil status`, `trefoil run`, `trefoil doctor`. Tests use fake adapters and a fake hardware backend, so they run offline with no GPU and no vendor CLIs.
- **M2 Handoffs and hygiene.** Handoff packet writer and reader, project map builder, and the hygiene check.
- **M3 Crystallizer.** Transcript mining (Claude Code and Codex first), tool proposals, replay tests, read-only/write classification, approval flow, the shared MCP server, the registry with retirement, and the token-savings report.
- **M4 Canary analyzer.** Three simulation-scored tasks, N-sample runs, confidence intervals, history.

### Not in v1
- Cloud bridge: letting GitHub-connected cloud agents render and verify visual results, and letting agents from different vendors hand off to each other through GitHub.
- Automatic routing. v1 only records outcomes.
- Non-NVIDIA GPUs and macOS/Linux hardware backends. These are welcome contributor lanes.
- More than one example domain pack.

## v1 definition of done
- `uv run pytest` passes on Windows 11 with no GPU and no vendor CLIs installed.
- `trefoil doctor` shows GPU, CPU and RAM readings and which agent CLIs it found.
- Submitting two `gpu-heavy` tasks runs them one after the other, never together.
- The acceptance gate refuses a task whose evidence is missing.
- The crystallizer, run on the synthetic sample transcripts in the test fixtures, proposes at least one tool with a passing replay test.
- The canary analyzer produces a report with confidence intervals from recorded or fake model outputs.

## v1.1 owner requirements: governor mode

These come from the project owner after running Trefoil next to a busy production queue. Design: `GOVERNOR.md`.

1. **Failures become guards.** A failure that repeats must end as a code-enforced rule with its own test, not as a note. Project rules can be added as data (TOML) and must carry pass and fail examples.
2. **Quota-aware choices.** Trefoil chooses effort, model and expected time per job from the remaining quota and the reset time, prints its reason, and orders the queue. Hard caps set by the owner are never raised automatically.
3. **Refusal-aware routing.** Outcomes record `declined` and `punted` (an answer whose only advice is "go to a shop / contact support / hire a professional"). Work a lane declines goes to a lane that does it. Briefs carry the owner's authorization where it applies (for example, the device or system is the user's own). Owner-defined hard content limits apply to every lane and are never routed around. A real technical limit is reported as a technical fact with evidence.
4. **Reports and full power.** Periodic short reports to the owner. "Full power" (every lane at its top effort) runs only after the owner confirms it. Small jobs get the cheapest adequate tier.
5. **Method choice from hardware.** For 3D assets and video, Trefoil measures hardware ceilings and recommends a production method with reasons.
6. **Resource combinations.** Jobs declare resources (engine, browser, phone, GPU, RAM, VRAM, locks). Compatible combinations run together; the rest wait.
7. **Responsive machine.** New work never starts when free RAM, free VRAM or averaged CPU is past the owner's absolute limits. Running work is never paused or killed by Trefoil.
8. **Governor mode.** Trefoil can govern an existing external queue (pueue first) without owning its processes: it only releases tasks and keeps a decision log. A shadow mode logs decisions without acting.
9. **Seats.** Commander, executor and writer seats map to lanes in config. Each seat has a brief template; briefs are linted before submit; the executor writes a preflight note before it starts; a seat that will not do a task says so plainly.

## Technical direction
- Python 3.11+, managed with `uv`; the official MCP Python SDK; `nvidia-ml-py` and `psutil` for hardware; SQLite for state; `pytest`.
- Windows 11 with NVIDIA comes first. Keep OS- and GPU-specific code behind a small backend interface so contributors can add others.
- For the queue, consider wrapping pueue groups versus a small built-in SQLite queue. Pick one and record why in `docs/DECISIONS.md`.

## Contributor lanes (later)
GPU and OS backends, adapters for other agent CLIs, domain packs, canary tasks, and model-profile entries (a habit, its evidence, and its countermeasure check).
