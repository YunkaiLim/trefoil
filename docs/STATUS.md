# Trefoil handoff • 2026-12-14 (v1.1 governor mode)

## Done

The v1.1 owner requirements ([requirements](REQUIREMENTS.md), "v1.1 owner requirements") are built as modules and wired together for governor mode. [GOVERNOR.md](GOVERNOR.md) section 8 describes the built system and [the example configuration](examples/governor.toml) shows every key. The v1 core (queue, worker, gate, handoffs, hygiene, crystallizer, canary) is unchanged; its previous handoff is in the history of this file.

- **Governor core.** `trefoil.executors` (pueue status parsing, a task's log, release commands only), `trefoil.locks` (three read-only lock formats), `trefoil.resources` (slots, locks, RAM/VRAM amounts, warming tasks) and `trefoil.governor` (profiles, the tick, decision log). It releases with `enqueue`/`start`, stashes held queued tasks in run mode, sets group parallel to the lane cap once, and never pauses, kills or restarts a task.
- **Wiring** (`trefoil.wiring`, `build_governor`). Guards run through `guards.evaluate` with a context built from the task folder, card front matter, running tasks and queue history; refuse means skip, hold and unmet approvals mean hold. A tier that becomes a premium model needs the lane's approval file. A task without a tier gets one from `effort.tier` through the planner (low quota lowers it, full power raises it to the lane's top allowed tier); shadow mode reports it, run mode writes `EFFORT.txt` and `EFFORT_REASON.txt` before the release. Finished tasks are classified once with `failures.classify` (queue result, `pueue log` tail, `REPORT.md`/`NEEDS_LEAD.md`, the decline protocol line): quota holds the lane until reset, declines and punts go to `routing.jsonl` with a reroute suggestion, a repeated unknown failure writes a guard proposal, everything else is a note. Old finished tasks are only marked seen on the first run.
- **Effort, planner, full power** (`effort`, `planner`, `power`), **guards and failures** (`guards`, `failures`, [GUARDS.md](GUARDS.md)), **seats, lint, preflight, routing** (`seats`, `brieflint`, `preflight`, `routing`, the `seats/` templates and protocols), **report, methods, skills, quick cards** (`report`, `methods`, `skills`, `quick`).
- **Commands** (`trefoil.cli_gov`): `gov status | shadow | run [--once] [--interval S] [--ticks N] | explain TASK_ID`, `quick`, `guards list | test | proposals | accept`, `lint`, `report`, `power full | off | status`, `route explain`, `method suggest`, `skills suggest`. `gov` loops sweep full power each tick and write a report every `[report] every_minutes`.
- **Shared changes from the module notes.** `JobQueue.hold_lane`, `PueueClient.log` (read only), `[quick]` registered as a config table, `hygiene.contradictions` made public for lint rule TF03, the `seats/` folder packaged into the wheel, `report` counts guard-refused (skipped) tasks as held with their reason, and the module notes' open readings moved to [PROPOSALS.md](PROPOSALS.md) P13-P19.

## Evidence

Windows 11, CPython 3.11, pytest 9, run with `uv run --no-sync python -m pytest -p no:cacheprovider -o addopts= -q --basetemp <temp> tests` and `GIT_CEILING_DIRECTORIES` set to the temp root.

- Before the integration (modules only): 912 passed. After it: 943 passed, 0 failed (full suite, final run).
- New integration tests: `tests/test_wiring.py` (guards through the governor, effort streak, lane model approval, planner tier in shadow and run, quota and full power moving the tier, finished-task handling, shadow holds kept in memory, decline routing with reroute suggestion, unknown failure to proposal, clean run as passed, explain writes nothing, quota from the queue, report modes, bounded folder listing), `tests/test_cli_gov.py` (every new command in-process), `tests/test_examples.py` (the example configuration loads through every module and its guard examples pass).
- Module tests: `test_pueue_executor`, `test_locks`, `test_resources`, `test_governor`, `test_effort`, `test_planner`, `test_power`, `test_guards`, `test_failures`, `test_seats`, `test_brieflint`, `test_preflight`, `test_routing`, `test_report`, `test_methods`, `test_skills`, `test_quick`.
- Offline: `tests/conftest.py` has an autouse guard that refuses any `pueue`/`pueued` process and any non-loopback connection; `test_the_offline_guard_refuses_a_real_queue` proves it. Every governor test talks to a fake pueue (`FakePueue`, `LoggingPueue`), and `test_the_client_has_no_way_to_pause_kill_or_remove_a_task` checks that the client can only read and release.
- Privacy scan over every tracked and untracked file: no personal names, e-mail addresses other than `example.invalid`, absolute user paths or project words; a few folder and file names in test data were made generic.

## Not done

- Nothing ran against a live pueue daemon, real hardware or a vendor CLI in this round. The JSON shape of `pueue log --json --lines N` is read tolerantly but is unverified against a real pueue 4.x.
- The built-in worker (`submit`/`run`) does not use effort, guards, lint, routing or failure classes yet (P19). There is no `gov submit` command; add governed work with `pueue add --stashed`.
- Rerouting is a suggestion only. The governor does not check quota windows at admission (quota reaches it through lane holds and the planner's tier). Owner requests for sandbox write roots, empty-output detection, quota that must last until a date and a premium parallel cap are proposals (P17, P18).
- The wheel's `seats/` force-include was not checked with a real build.

## Pitfalls

- Run `trefoil gov shadow --once` and `trefoil gov explain ID` before the first `gov run`. The built-in guards apply to external tasks: a brief without a time box, an absolute-clock time box, a round above the budget or a public action is skipped or held. Disable what a queue cannot meet in `[guards] disabled`.
- Run mode writes `EFFORT.txt` and `EFFORT_REASON.txt` into task folders that lack them (`[governor] write_effort = false` turns that off). It never overwrites a file.
- Shadow mode still records routing outcomes and counts unknown failures (Trefoil's own records), and keeps quota lane holds in memory only. Its first run marks already-finished tasks as seen.
- `cpu_percent` (default 90) still checks one sample next to the average; set it to 0 to rely on `cpu_avg_percent_max` (P16).
- Only paused tasks listed in `paused_by_governor` are resumed. `pueue start` ignores the group's parallel limit, so the governor checks lane cap, group limit and group pause first. A daemon restart that resets parallel shows as a note every tick; restart `gov run` to re-apply the caps.
- Keep test scratch folders outside enclosing Git repositories, or set `GIT_CEILING_DIRECTORIES`; otherwise Git can find a parent repository and break listing-based tests.
