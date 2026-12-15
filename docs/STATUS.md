# Trefoil handoff • 2026-12-15 (integration, hardening, owner's words)

Eight branches, seven draft pull requests. Nothing here is merged; the lead merges.

## Latest: the owner's words, handoffs and research (#35, `duet/owner-words-1215`)

The owner asked that every handoff to another model keep the owner's words unchanged, that work one model refuses go to whichever model can do it (local models included), that every handed-on brief carry the owner's words first and then the judgment, analysis and breakdown of two named lanes, that one lane research the owner's logs before each task runs, and that only results that fit the request go forward. Draft #35, based on `duet/integration-1215` ([D49](DECISIONS.md), [D50](DECISIONS.md), [D51](DECISIONS.md), GOVERNOR.md 8.12 and 8.13):

| Ask | Before | Now |
|---|---|---|
| Words unchanged | TF04 only checked that an `Owner's request, verbatim:` line exists | `trefoil seal` keeps the owner's words with a fingerprint; the governor compares the line at every new release and holds a changed, unknown or lost line (`[governor] owner_words`); `trefoil lint` reports `OW01` |
| Refused work moves on | a decline or punt only logged a suggestion | by default one stashed copy goes to the best other lane, from the category's list and then every enabled governed lane, local models included (`[routing] reroute = "copy"`, `reroute_scope = "all"`); only a card declined before any work |
| Owner's words first, then the analysis | no layout rule | the verbatim line comes first and each `[governor] analysis_from` lane's `## Analysis from <lane>` follows it, or the brief is held (`handoff_order`); `OW02`; the seat templates and `seats.render(analyses=...)` write it that way |
| Research before each run | none | `[governor.research]`: a `-rs` task in the research lane reads the owner's listed `log_dirs` for reusable work and missed points, writes `RESEARCH.md`, and the governor puts it into the brief before the release |
| Results screened | a clean run passed whatever it did | `Request check: met / partly / not met`, or a reviewer's `REQUEST_CHECK.md`; `partly` and `not met` fail as `off-request` and hold the work after it (`request_screen`) |

Evidence: `tests/test_owner_words.py` (40) and `tests/test_handoff_research.py` (35), offline with the fake queue and synthetic folders. On 8f7007b all 16 check runs are green: **1399 passed, 6 skipped, 2 xfailed** on each of ubuntu and windows with Python 3.11 and 3.12, and the real-pueue jobs pass.

Needs lead (also in #35): the checks hold by default, so after an upgrade a brief with an unsealed or late verbatim line is held until it is sealed and laid out, or the setting is `"note"`; rerouting now copies by default, which changes D50's opt-in; `analysis_from` and `[governor.research]` are empty by default because lane names are the owner's; the `Owner authorization:` line may stay above the owner's words; the governor edits a brief only inside the research block; `trefoil run` and `trefoil quick` check none of this.

Merge #35 after #29. It touches `governor.py`, `wiring.py`, `cli_gov.py` and `docs/DECISIONS.md`, so it conflicts with #30 to #34 the same way they conflict with each other: two additions at the same place, keep both.

## Done

**Step 1: one integration branch (#29).**

- `duet/integration-1215` starts at `lead/production-1` (597c9a3) and merges, with every commit kept: #24 (the stack #14, #15, #16, #17, #20, #23, #24), then #19, #21 and #22. The ten old pull requests stay open; close them after #29 is merged.
- Both behaviours are kept in every textual conflict with the five new lead commits; the list is in the description of #29. #19's proposal P20 is now P25, because #24 also added a P20.
- Where features truly collide, the safer reading ([D43](DECISIONS.md)): a quota copy (D41) is added stashed, not delayed, while an order file is in use or the original has an `after` list; no lane is reported idle while a memory danger line is crossed or while the lane is at its scaled cap; a paused task the governor resumes still goes before the order file's first entry.
- Lead decisions on #16 ([D42](DECISIONS.md)): `unlisted` stays in the order file; an order file that exists but cannot be used holds every new release, with one note per episode; a missing file means "no order file"; with `unlisted = "hold"` and nothing listed queued, the hold reason says so.

**Step 2: one pull request per issue, each based on `duet/integration-1215`.** All five issues are done.

| Issue | Pull request | Branch | Decision | What it adds |
|---|---|---|---|---|
| #28 | #30 | `duet/28-start-before-admission` | D44 | Names a task that started without a release, once; brief lint TF08 and TF09; the admission guard checks `done_when` paths against the write list. |
| #26 | #31 | `duet/26-acceptance-debt` | D45 | `event: debt` rows and an "Unreviewed" report section for finished work nobody reviewed; the idle message names the empty queue. |
| #25 | #32 | `duet/25-slot-disk-accuracy` | D46 | The `gpu-heavy` slot follows a declared lock file; disk growth per running task; free space per drive in the report. |
| #27 | #33 | `duet/27-known-failure-baseline` | D47 | A known-failure baseline for the `test_report` check, and `trefoil gate baseline`. |
| #18 | #34 | `duet/18-config-notes-once` | D48 | Config notes printed once per config load, again when `trefoil.toml` changes. |

Nothing in step 2 stops, pauses or signals a running task, and no existing guard was loosened.

## Evidence

- **#29**, GitHub Actions on 583b1cd and on 59ebfef: `uv run pytest` passed **1324, 6 skipped, 2 xfailed** on each of ubuntu and windows with Python 3.11 and 3.12; `ruff check .` passed in each job; the real-pueue Integration workflow passed 6 tests on each of ubuntu and windows with pueue v3.4.1 and v4.0.1. All 16 check runs green.
- **#30, #31, #32, #33, #34**: all 16 check runs green on each head (ee945d5, 629fc67, 44cc1cb, d8ef499, 4d0bb93).
- **Linux, authoring machine**, `python -m pytest` with the project's dependencies installed: `duet/integration-1215` 1324 passed, 6 skipped, 2 xfailed; `duet/18-config-notes-once` 1339 passed, 6 skipped, 2 xfailed. The other four branches were checked there on their own test files and in full by CI.
- **All five together.** `duet/hardening-combined-1215` is #29 plus #30, #31, #32, #33 and #34 merged in that order, conflicts resolved by keeping both sides. On 618a770 the full matrix is green: **1414 passed, 6 skipped, 2 xfailed** on each of ubuntu and windows with Python 3.11 and 3.12, 6 passed in each of the four real-pueue jobs, and the same count on the authoring machine. It is a reference only, with no pull request; see "Open pull requests".
- The first push of step 1 (644a303) had one failing new test (wrong expected wording, behaviour right); corrected in 583b1cd.

## Not done

- No real queue, AI CLI, GPU or delivery endpoint was exercised beyond the pueue daemon in CI.
- #25: the GPU-memory-by-process-tree signal is not built (the queue reports no process id); the disk floor itself still reads one path.
- #26: no command writes the accepting outcome row; a marker file or a tool's row does.
- #28: `pueue restart --in-place` is not detected.
- #18: the loop does not reload a changed config; it says the file changed.

## Open pull requests, in merge order

1. **#29** `duet/integration-1215` into `lead/production-1`. Then close #14, #15, #16, #17, #20, #23, #24, #19, #21 and #22.
2. **#30** (#28), 3. **#31** (#26), 4. **#32** (#25), 5. **#33** (#27), 6. **#34** (#18). Each targets `duet/integration-1215`; retarget to `lead/production-1` once #29 is merged.
7. **#35** (`duet/owner-words-1215`), the owner's words, handoffs and research; same target. It is not in `duet/hardening-combined-1215`.

The five hardening branches were cut from the same commit, so from the second one on they conflict with what was merged before. Every conflict is two additions at the same place; keep both:

- `docs/DECISIONS.md`: each appends one entry at the end (D44 to D48). All five.
- `src/trefoil/governor.py`: the `from trefoil import ...` line, new `TickResult` fields, new lines in `Governor.__init__`, the `TickResult(...)` call at the end of `tick`, and new rows in `_log_tick`. #30, #31, #32, #34.
- `src/trefoil/cli_gov.py`: the import block, new lines in `_print_tick`, one new helper each and one new argument each to `compose_report`. #30, #31, #32.
- `src/trefoil/wiring.py`: the import line, new `compose_report` parameters and report sections. #30, #31, #32, #34.
- #33 conflicts only in `docs/DECISIONS.md`.

`duet/hardening-combined-1215` has these merges already made, one merge commit per pull request, so each resolution can be read with `git show <merge>`. Two ways to use it: merge the pull requests one by one and copy the resolutions, or merge that branch after #29 and close #30 to #34. Delete it if it is not wanted.

## Needs lead

Each pull request has its own "Needs lead" section; the points that change behaviour:

- **#29.** While the order file cannot be used, a paused task is still resumed. The "one note per episode" state lives in memory, so a restart writes the note once more. A quota copy `<label>-rq` stays held under `unlisted = "hold"` until listed.
- **Still open from #24:** the caps `warmup_seconds` at most 86400 and `danger_cooldown_minutes` at most 10080.
- **PROPOSALS.md P20 to P25** wait for a decision.
- **#30 (#28).** The admission guard also refuses on `done_when` paths outside the write list. A delayed add, the D41 quota copy with a delay included, is named when the queue starts it. TF09's default factor is 20.
- **#31 (#26).** One `debt` row per task per episode, not one per backlog. Failed tasks count as debt. Open pull requests are read with the `gh` CLI. The idle wording changed from `backlog empty` to `queue empty, refill needed`.
- **#32 (#25).** A lock file that reappears is counted (`2 of 1 in use`), not enforced. "Work dir" is read as the task folder. Disk sampling is off by default. The growth warning has no hook report of its own.
- **#33 (#27).** Only a plain `<failure>` can be in the baseline; `<error>` and timeouts always fail. Stale entries are listed, never failed. `stale_days` defaults to 14. A known test that did not run is named, not failed.
- **#34 (#18).** Each start of `gov` is one config load, so `gov shadow --once` under a scheduler prints its notes every time.

## Pitfalls

- A delayed quota copy (no order file, no `after` list) is still enqueued by the queue itself and can start before the next admission check. Set an order file, or keep `requeue_on_quota` off, where a fresh check at release is mandatory.
- The first poll of a mode seeds its seen file with existing completions. A restart resets the idle timer and the per-episode notes.
- On Windows use the locked time-zone dependency. When pytest scratch is inside a checkout, set `GIT_CEILING_DIRECTORIES` to its parent so fixture repositories stay isolated.
- Two tests in `tests/test_cli_m3.py` need the package installed (`uv sync`), not only `src` on the path: one starts `python -m trefoil.cli`, one looks for the `trefoil` command.
- `duet/hardening-combined-1215` moves when a hardening branch changes after review; merge the pull requests' heads, not a stale copy.
