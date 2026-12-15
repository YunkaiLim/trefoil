# Trefoil handoff • 2026-12-15 (integration branch)

Branch `duet/integration-1215`, pull request #29 into `lead/production-1`. Nothing here is merged; the lead merges.

## Done

- **One integration branch.** `duet/integration-1215` starts at `lead/production-1` (597c9a3) and merges, with every commit kept: #24 (`duet/11-critique`, the stack #14, #15, #16, #17, #20, #23, #24), then #19, #21 and #22. The ten old pull requests stay open; close them after #29 is merged.
- **Conflicts with the five new lead commits.** Both behaviours are kept in every textual conflict (`config.py`, `governor.py`, `cli_gov.py`, `GOVERNOR.md`, `PROPOSALS.md`, `README.md`, `docs/examples/governor.toml`); the list is in the description of #29. #19's proposal P20 is now P25, because #24 also added a P20.
- **Where features truly collide, the safer reading** ([D43](DECISIONS.md)): a quota copy (D41) is added stashed, not delayed, while an order file is in use or the original has an `after` list; no lane is reported idle while a memory danger line is crossed or while the lane is at its scaled cap; a paused task the governor resumes still goes before the order file's first entry.
- **Lead decisions on #16** ([D42](DECISIONS.md)): `unlisted` stays in the order file; an order file that exists but cannot be read or parsed holds every new release, with one note per episode; a missing file means "no order file"; with `unlisted = "hold"` and nothing listed queued, the hold reason says "the order file lists nothing that is queued".

## Evidence

- GitHub Actions on 583b1cd, both the push and the pull request runs: `uv run pytest` passed **1324, 6 skipped, 2 xfailed** on each of ubuntu and windows with Python 3.11 and 3.12; `ruff check .` passed in each job.
- The real-pueue Integration workflow passed 6 tests on each of ubuntu and windows with pueue v3.4.1 and v4.0.1.
- The first push (644a303) had one failing new test on all four jobs: `test_a_quota_copy_is_stashed_not_delayed_while_an_order_file_is_in_use` expected the wrong hold wording. The behaviour was right; the test was corrected in 583b1cd.
- On the authoring machine only the governor test files ran (`tests/test_interplay.py`, `test_ordering.py`, `test_quota_requeue.py`, `test_governor.py`, `test_wiring.py`, `test_governor_idle.py`, `test_agreement.py`: 189 passed), because the project's dependencies were not installed there. The full suite count above is from CI.

## Not done

- No real queue, AI CLI, GPU or delivery endpoint was exercised beyond the pueue daemon in CI.
- The hardening issues #28, #26, #25, #27 and #18 are separate pull requests on top of this branch; see the list under "Open pull requests" once they exist.

## Open pull requests, in merge order

1. #29 `duet/integration-1215` into `lead/production-1`. After it merges, close #14, #15, #16, #17, #20, #23, #24, #19, #21 and #22.

## Needs lead

- While the order file cannot be used, a paused task the governor may resume is still resumed (it was admitted before). Say so if a broken file should hold resumes too.
- The "one note per episode" state (order file, memory danger against idle) lives in memory: a restarted governor writes the note once more.
- A quota copy carries the label `<label>-rq`. With `unlisted = "hold"` it stays held until that label is listed. An alternative is to let a copy inherit its original's place in the file.
- Still open from #24: the caps `warmup_seconds` at most 86400 and `danger_cooldown_minutes` at most 10080.
- PROPOSALS.md P20 to P25 wait for a decision.

## Pitfalls

- A delayed quota copy (no order file, no `after` list) is still enqueued by the queue itself and can start before the next admission check, as in the lead's handoff. Set an order file, or keep `requeue_on_quota` off, where a fresh check at release is mandatory.
- The first poll of a mode seeds its seen file with existing completions. A restart resets the idle timer and the per-episode notes.
- On Windows use the locked time-zone dependency. When pytest scratch is inside a checkout, set `GIT_CEILING_DIRECTORIES` to its parent so fixture repositories stay isolated.
