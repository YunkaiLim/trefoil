# Trefoil handoff • 2026-12-14

## Done

The fix-round1 series starts at `536ef99`. Read [requirements](REQUIREMENTS.md) and [design](DESIGN.md) for the core and configuration. The [quickstart](../README.md) exercises a local job without a vendor account.

- The queue finishes a job and records its usage in a single SQLite transaction. It supports approvals, disable switches, lane and shared-account caps, priority, cooldowns, cancellation, retries and orphan evidence recovery.
- The worker scopes GPU checks, isolates its state from diffs, bounds shell command trees and keeps passed jobs intact when subsequent cards fail to load. Status includes configured window balances.
- Vendor wrappers keep model flags and Claude turn limits. Codex gets an explicit sandbox and repository handling. The worker stores reported model and usage when available. Doctor handles a broken config and looks for agy. MCP config has a uv fallback.
- Packets include changed paths when a Git base is available. Requested map slices carry freshness warnings. Rule checks recognize section reasons, English and Chinese negation and an optional missing-guard check.
- The crystallizer understands literal Codex exec inputs, Windows arguments, simple chains and pipelines. Project-code tools require approval. The canary uses three seeds, a revised rating simulation, a corrected comparison rule, confirmation for larger batches and tagged or resettable baselines.

## Evidence

Windows, CPython 3.11.9, pytest 9.2.0, uv 0.12.6. All test runs used local fakes, stub programs or synthetic fixtures.

- `uv run pytest` after item 18 returned 396 passed, 0 failed. A focused selection across all 18 items returned 41 passed.
- `uv run pytest tests/test_runner.py::test_quota_window_holds_a_job_that_would_run_past_the_budget` passed in 20 separate consecutive invocations. The external root-cause verifier returned 40 passed across both variants.
- `uv run pytest -s tests/test_gate.py::test_shell_timeout_terminates_descendants` observed one child and zero survivors with a two-second local ping timeout.
- In the Windows incident replay, 11 jobs finished and 13 stayed queued on exhaustion. After simulated resets, 24 finished with exactly 24 outcomes. The deputy peak was 3. Shared-account claims reserved 60 minutes across six submitted cards and held four.
- The equal-distribution canary harness ran nine sets of 150 comparisons. One set produced one false regression. All other sets produced zero. The synthetic regression fixture also triggered the expected alarm.
- A synthetic schema-v3 database migrated to v8 with its old outcome retained. A previously enabled pytest tool returned to proposed.

## Not done

- The requested original Codex evaluation directory was missing. Separate read-only analysis of the verifier's 12 copied samples found 10 sessions, 116 actions, 14 directly parseable shapes and no proposals at default thresholds. Synthetic fixtures produced proposals. The original-data proposal requirement remains open.
- No calls to live vendor CLIs, live GPU probes or Linux execution in this round. In particular Codex outside Git (B11), headless Claude permission behavior and agy flags still need owner verification.
- Real vendor balances, automatic routing, model profiles, domain packs and a Gemini log reader remain outside this fix series. No publication or remote changes.

## Pitfalls

- Back up local state before upgrading. Schema v8 preserves previous history but excludes older single-seed runs from comparisons. Baseline reset retains history.
- The budget is a local time throttle. A vendor error match only holds future starts after detection. In-flight calls can still finish. Capacity accounting uses the current account assignments and weights.
- Keep test scratch folders outside enclosing Git repositories, or set GIT_CEILING_DIRECTORIES to the test temp root. Otherwise Git can discover an ignored parent and break fixture scans.
- Orphan recovery knows the evidence results, not the original exit code. File gates can pass on pre-existing files. Diff checks include pre-existing edits outside the state directory.
- Mining never evaluates JavaScript. Dynamic helpers, complex PowerShell and shell-only programs may be skipped or need review. Replaying a recorded tool does not test OS launch. Review generated tools and inputs before enabling them.
- Canary scratch repositories cannot suppress global CLI instructions or guarantee vendor isolation. Missing-guard warnings only check local references.
