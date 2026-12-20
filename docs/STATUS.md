# Trefoil handoff • 2026-12-16 (second audit fixes and issue 49)

**Status.** Trefoil is early: it has only just started running against a real queue (in shadow mode), and it is still being optimised. It is not ready to replace an existing release script. Field results are in [FIELD_TESTS.md](FIELD_TESTS.md). Earlier handoffs are in the history of this file (`git log -p docs/STATUS.md`); the one before this lists the field test fixes (#41, #43 to #48, D74 to D77), which this branch keeps unchanged.

**Where it is.** Branch `fix/audit2`, cut from `integrate/1216b` (3748199). Not pushed: the lead merges and pushes.

## Done

A second independent audit ran the tool against a copy of a working queue's log and status (read only) and found five high, five medium and three low findings. Each was checked again on this branch first: all of them still reproduced on `integrate/1216b`, none had been fixed by the merges before it. The audit's cases are now regression tests in the repository's own test files. Decision D78 covers the choices.

| Finding | Fix | Commit |
| --- | --- | --- |
| (a, high) `gov shadow` ran the `[report] hook` for a memory danger alert; GOVERNOR.md 8.5 and 8.11 disagreed | shadow writes the alert files and runs no hook; `gov run` runs it, and a failing hook fails the loop; both sections now say the same | fb209fb |
| (b, high) a `gov run` restarted while `[lanes.X.scale]` had lowered a group left it at the lower parallel for good | what the scaling set and the owner's earlier parallel are kept per group in `governor_scale.json` (`run_groups`); only a parallel changed outside the governor hands the group back | a006482 |
| (c, high) in `gov agreement` an earlier `release` hid a later `hold`, so an unsafe start counted as an agreement | a start is judged on shadow's latest decision before it | e1b1ca1 |
| (d, high) reason groups matched words anywhere: "CPU" in a folder name made a start hardware-unsafe, "quota" in a path beat the guard, `require:` guards were grouped as "task folder" | groups are read from the start of each reason, in the governor's own wording (guard hits and refusals first, then the cap, hardware and quota sentences) | e1b1ca1 |
| (e, high) `trefoil doctor` hid problems in `[governor]`, `[report]` and the other extension tables and exited 0; pueue 4's bare `Error:` line hid the cause | doctor reads every extension table with its owner's loader, lists the problems and exits 2 (a broken `[governor]` shows the section as "not checked"); the pueue client joins the heading with the cause lines | 469555f |
| (medium) agreement handover edge cases | a shadow line stamped up to half a tick after the start still sees a freed slot; a full shared account is judged as a handover over its lanes. Two starts in one freed slot stay one broken cap (kept; see Not done) | e1b1ca1 |
| (medium) `gov agreement --since` measured the tick over the whole log and dropped a run of releases that began before `--since` | the tick is measured inside the span; such a run counts from its first line inside it; a gap that ends at `--since` is left out | e1b1ca1 |
| (medium) `Governor.tick()` called `pueue status --json` twice | one call per tick | d014f34 |
| (medium) NaN, infinity and overflowing spans crashed the CLI | `--interval`, `--window-min`, `--tick-s`, `--since`, `power full --until` and `channel html --watch` refuse them with exit 2 | d014f34 |
| (medium) `gov explain` printed `last logged: None`, left out the group's config note, used shadow's scaled caps under `gov run`, lost the disk growers and did not say a GPU task was counted with the gpu-heavy estimate | all five fixed; `--mode run\|shadow`, by default the mode of the newest log line | d014f34 |
| (low) a scale with only `*_below` bands stayed at its lowest cap forever; shadow never named a scaled group's parallel above `max_parallel` | such bands are a config error; the drift note covers scaled lanes | d014f34 |
| (low, round 1) `doctor` did not know `agy.cmd` and `agy.bat` | recognised | 469555f |
| (low, round 1) README.zh-CN.md status line out of date; FIELD_TESTS.md test count left out the 2 xfail tests | synced; 1766 collected | the docs commit of this handoff |

**Issue 49** (4d50478). The decision-log and stdout dedup keys compare reasons, and for stdout the notes, by template: live values (MB, GB, %, C, W, minutes, seconds, and counts such as `2 of its 2`) are masked. A hold whose VRAM number moves a little every tick is logged and printed once, with the numbers of the tick that wrote it, and again when a check starts or stops holding. The report counts a stashed task whose `enqueue_at` is still ahead as `scheduled`: not held, not waiting, its own column and JSON list; a lane whose only waiting tasks are scheduled is idle with "nothing ready to run: N scheduled (next at ...)", never "check why they are held". `gov agreement` gives the same verdicts on a log written with the new dedup (tested). The issue is left open for the owner to close.

## Evidence

- `uv run ruff check src tests`: all checks passed.
- `uv run pytest`, offline (no `TREFOIL_PUEUE_DIR`): **1896 passed, 9 skipped, 2 xfailed**. Windows 11, Python 3.12.
- `uv run pytest` with `TREFOIL_PUEUE_DIR` set to a folder with pueue 4.0.5: **1903 passed, 2 skipped, 2 xfailed**. The 7 real-pueue tests pass; the two skips are Windows limits (no memory limit for a bot process, no right to create links).
- The audit's own 22 cases, run against this branch from a scratch copy (they assert the old behaviour): 18 fail now, as they should. Of the 4 that pass, 2 are positive checks of a tuned production config, 1 is that config's own inference rule (a config matter, not code), and 1 is the account handover, which the audit calls without the lane-to-account map that `gov agreement` now passes in.
- CI has not run: nothing is pushed.

## Not done

- **Two starts at the same moment in one freed slot** (audit, medium). The one with the higher id is the unsafe item; the other took the slot. One broken cap is one unsafe item, and the gate is closed either way, so this is left as it is (tested, D78).
- **Writing an unchanged hold again every N minutes** (#49, optional). Not built.
- **A queue doctor cannot read** still exits 0: it is not a configuration problem, and doctor must work with a broken setup.
- **`gov explain` under `gov run`** uses run mode's scaled caps, but the `effort-streak` guard still counts shadow's releases there.
- **Not code.** The audit's production-config findings (an inference rule for GPU work that also matches briefs saying a tool must not be run, a group parallel above its lane cap, disk sampling off) belong to that installation's `trefoil.toml`. The wording of issues #42 and #45 and old branches with private author names are for the owner.
- **#42, done (D79).** Arena bots on Windows now run in a job object holding `memory_mb`; a bot whose limit cannot be set is not played. macOS uses the POSIX path but is untested (CI runs Linux and Windows).
- **P41.** A later attempt that ended `ok` does not release what waits for the earlier attempt's queue id.
- **Not built.** Burst detection (#44, item 3). Exit codes per lane (D76 keeps the option open).
- **Not run against a real queue.** None of these fixes has met the field queue yet. Next: restart the shadow run on this build, run another shadow day, then `gov agreement` again.

## Pitfalls

- **`governor_scale.json` has a `run_groups` key** next to the per-mode caps. Older builds ignore it; deleting the file makes a lowered group the owner's again.
- **A scale needs an `*_at_least` band** unless its lowest cap is `max_parallel`. Tests that want a lane pinned at 1 use a second band that never matches.
- **Doctor exits 2 on any extension-table problem now.** A test that writes a deliberately odd table and expects 0 must make the table valid.
- **The dedup key masks numbers with a unit, and counts**, not ids. A reason whose meaning lives in a bare number (`waits for task 12`) stays distinct; a new reason wording that puts a live value in a bare number would be logged on every tick again.
- **`gov explain` decides as shadow** (nothing is released) with the scaled caps of `--mode`; it reads the decision log, the scale file and the folders, and writes nothing.
- **The run's window (D76).** A test that writes an answer file must give it a time inside the fake run (`on_clock` in `tests/test_wiring.py`).
- **Unset owner-words keys only note (D74)** while nothing is sealed.
- **Decision numbers collide** when branches are cut from the same base. Renumber at merge time, then grep for each number.
- **Never `pueue start --group`** on a force-start group: it wakes every paused task of the group.
- **Restart the loop after a config change.** A running `gov shadow` or `gov run` keeps the config it loaded.
- **Real-pueue tests** start their own daemon with a temp config and a free port and never touch the machine's queue. Set `TREFOIL_PUEUE_DIR` to a folder with `pueue` and `pueued`.
