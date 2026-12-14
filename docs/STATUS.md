# Trefoil handoff • 2026-12-15

## Done

- The governor and worker use UTC vendor reset hints for quota holds, with an eight-day ceiling. Sanitized countdown, AGY error and Claude clock fixtures exercise the governor through restart.
- D41 adds a single opt-in quota copy per original. Local holds, other failures in the same tick and ordered fallback groups affect the destination. Shadow records the plan only.
- Governor loops use the existing idle watchdog for free slots, including partially occupied lanes. Run mode batches new idle events through the report hook. Shadow writes local records and skips hooks.
- [Three-lane settings](examples/quota-resume.toml) show same-group continuation. Merge the keys into existing tables and keep the adapters, limits and hook.
- See [the operating notes](GOVERNOR.md#84-finished-tasks), [D41](DECISIONS.md#d41-one-opt-in-copy-after-quota-exhaustion) and [the example](examples/governor.toml). Earlier governor work and its tests are in the previous handoff in Git history.

## Evidence

- Windows, Python 3.12.14, pytest 9.2.0, offline uv. Full `uv run pytest` runs passed 1047 tests after reset handling, 1065 after D41, 1086 after idle reporting and documentation, and 1089 with the three-lane example.
- `uv run pytest tests/test_quota_reset.py tests/test_runner.py::test_worker_uses_vendor_reset_before_cooldown -q` passed 20 tests. `uv lock --check` resolved 41 packages.
- `uv run pytest tests/test_quota_requeue.py tests/test_pueue_executor.py -q` passed 38 tests. Checks include the exact add arguments, failed state writes, uncertain adds, restart and copy recursion.
- `uv run pytest tests/test_governor_idle.py tests/test_scheduler.py -q` passed 50 tests, including hook failures, the strict time boundary, shadow suppression, holds, backlog and shared limits.
- `uv run pytest tests/test_examples.py -q` passed 4 tests. Each simulated launcher kept its own group and command for a 139h10m18s delay.

## Not done

- No real queue, AI CLI, GPU, production config or delivery endpoint was exercised. Fake queue arguments and stub delivery do not establish live acceptance.
- No deployment, push or remote review. Idle events request a refill. They do not choose new work. A copied launcher must implement its own checkpoint recovery.

## Pitfalls

- The first poll of a mode seeds its seen file with existing completions. Start monitoring before the failure. A restart resets the idle timer. Preserve the decision log and seen files and use one run governor.
- An add is attempted at most once. Inspect the queue after a timeout or a crash between the seen-file write and submission. The `-rq` suffix is reserved. Confirm the same command and cwd are portable before enabling fallback groups.
- Pueue owns delayed enqueueing and may start work before the next admission check. A later extension of a hold does not change a delay already sent. Keep the opt-in off where a fresh check at release is mandatory.
- On Windows use the locked time-zone dependency. When pytest scratch is inside a checkout, set `GIT_CEILING_DIRECTORIES` to its parent so fixture repositories stay isolated.
