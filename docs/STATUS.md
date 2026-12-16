# Trefoil handoff • 2026-12-16 (field test fixes on one integration branch)

**Status.** Trefoil is early: it has only just started running against a real queue (in shadow mode), and it is still being optimised. It is not ready to replace an existing release script. Field results are in [FIELD_TESTS.md](FIELD_TESTS.md). Earlier handoffs are in the history of this file (`git log -p docs/STATUS.md`).

**Where it is.** Branch `integrate/1216b`, cut from `lead/import-1216` (7f0ea16), with three fix branches merged into it with `--no-ff`, in this order: `fix/upgrade-order`, `fix/outcome-reading`, `fix/paused-group`. Not pushed: the lead fast-forwards `lead/import-1216` and pushes.

## Done

**The field test (2026-12-16).** One afternoon of `gov shadow` next to an existing release script on a working queue, releasing nothing. 23 tasks of governed groups really started; 15 could be compared and 0 agreed; 8 were started by the queue between two ticks and not judged. Shadow changed nothing in the queue. What went wrong became issues #41 to #49; FIELD_TESTS.md has the detail and the audit corrections.

**The fixes.**

| Issue | Where | Decision | What changes |
| --- | --- | --- | --- |
| #48 | `lead/import-1216` (33f2f85) | | `gov agreement` judges a handover in a full group on the queue's real start and end times, so a slot that freed between two ticks is no longer "reality was unsafe"; `--since` limits the tick count. |
| #43 | `fix/upgrade-order` | D74 | `owner_words`, `request_screen`, `handoff_order` and `[entropy] check`, while `trefoil.toml` does not set them, hold only a brief whose owner request is sealed and note every other one; before the first `trefoil seal` they only note. An explicit value always wins. `gov shadow` and `gov run` say it once as a config note, `trefoil doctor` under Governor; `trefoil init --governor` writes the keys as `"hold"`. |
| #45 | `fix/upgrade-order` | D75 | Order-file entries may be tables (`task` or `id`, `why`, `after` or `after_done`), with a `held` list (`held_why`) and `note` for comments. A release script's JSON is read as it is: keys Trefoil does not read are named once in a note; in TOML an unknown key still fails closed. The file's `after` works like a card's `after`; its `why` is shown with the order position and on every wait it causes. `gov agreement` counts `owner held` and the file's waits as the release order. |
| #41 | `fix/outcome-reading` | D76 | A run's files (answer files, `NEEDS_LEAD.md`, `PREFLIGHT.md`, `REQUEST_CHECK.md`) count only inside the run's window (`[governor] answer_grace_seconds`, 120 s), cut at the neighbouring runs of the same folder. Retries (same folder, same label) are linked in outcome notes, `gov explain` and the report; a failure a later attempt made good is listed as superseded. `[governor] exit_codes` maps a wrapper's exit codes to existing kinds. |
| #46 | `fix/outcome-reading` | D76 | New kind `partial` (`[governor] partial_markers`, default `partial`, `blocked`, `not done`): never counted as delivered or recorded for routing; tasks that wait for it stay held, as for `off-request`, until a reviewer's `REQUEST_CHECK.md` says met. The governor logs `event: paused` and `event: resumed` for governed runs; the report lists "Paused runs" and answer files written while paused. |
| #47 | `fix/paused-group` | D77 | `[governor.groups_paused]`: per governed group `"hold"` (default) or `"force-start"`. With `"force-start"` a paused group is no hold reason; every other check still applies; a release is `pueue start <id>` for that task, a stashed task is started directly, and the group is never resumed. `gov explain`, the report ("Queue groups"), `trefoil doctor` and `gov agreement` show the setting. |
| #44 | `fix/paused-group` | D77 | Restart hazard: a governed group with more Queued tasks than its lane cap behind a parallel above it is named in one tick note per change and one `event: restart_hazard` row; `gov status`, the report and `trefoil doctor` show it. A warning only. |

**The merge.**

- **Decision numbers.** All three branches had claimed D74. They are now unique and in merge order: D74 (#43), D75 (#45), D76 (#41, #46), D77 (#47, #44). P41 is kept. Every reference in GOVERNOR.md, PROPOSALS.md, the code comments and the tests follows.
- **Conflicts.** Each one was two additions at the same place, and both sides are kept: `governor.py` (the `from trefoil import` line, the settings fields, the `known` keys, the settings constructor, `TickResult`, the tick's result call, the decision-log rows), `cli_gov.py` (`governed_queue`), `doctor.py` (`GovernedQueue` and the JSON), `wiring.py` (`compose_report`'s JSON), GOVERNOR.md (the `gov explain` row) and DECISIONS.md.
- **Where the features meet in tests.** A #41 test of a later retry's `REQUEST_CHECK.md` now sets `request_screen = "hold"`, since #43 makes an unset key note. A #43 test of the request screen now gives its answer file the fake clock's time, since #41 reads only files inside the run's window.
- **A cross-feature test** in `tests/test_interplay.py`: a paused group set to `"force-start"` (#47), a release script's JSON order file whose second entry has `after_done` (#45), and a predecessor whose done marker says partial (#46). The follower stays held with the file's `why` in the hold reason and in the report; a reviewer's `REQUEST_CHECK.md` that says met releases it with `pueue start <id>`, and the group stays paused. It fails when any one of the three features is taken out.

## Evidence

- `uv run ruff check src tests`: all checks passed.
- `uv run pytest`, offline (no `TREFOIL_PUEUE_DIR`): **1832 passed, 9 skipped, 2 xfailed**. Windows 11, Python 3.12.
- `uv run pytest` with `TREFOIL_PUEUE_DIR` set to a folder with pueue 4.0.5: **1839 passed, 2 skipped, 2 xfailed**. The 7 real-pueue tests pass, among them the new one that force-starts tasks in a paused group by id and never resumes the group. The two skips are Windows limits: no memory limit for a bot process, and no right to create links.
- CI has not run: nothing is pushed.

## Not done

- **#42.** Arena bots have no memory limit on Windows.
- **#49.** Noise: an unchanged hold is logged and printed again on every tick when a live number (free VRAM) is part of its key; the hourly report calls delayed quota copies "held".
- **P41.** A later attempt that ended `ok` does not release what waits for the earlier attempt's queue id: a `partial` attempt keeps its followers held until a reviewer's `REQUEST_CHECK.md` says met. The crew records at the finish still read files newer than the run's start, not the run's window.
- **Not built.** Burst detection (#44, item 3). Exit codes per lane (D76 keeps the option open).
- **Not run against a real queue.** None of these fixes has met the field queue yet, and the field test's agreement report has not been run again since #48. Next: restart the shadow run on this build, set `[governor.groups_paused]` for the group that is paused on purpose, point the order file at the release script's JSON, map the wrapper's exit codes, tune the hardware thresholds and the inference rules the field test found too broad, run another shadow day, then `gov agreement` again.

## Pitfalls

- **The run's window (D76).** A test that writes an answer file must give it a time inside the fake run (`on_clock` in `tests/test_wiring.py`), or the file belongs to no run and the outcome reads no answer.
- **Unset owner-words keys only note (D74)** while nothing is sealed. A test or a setup that expects a hold sets the key to `"hold"` or seals the request.
- **Decision numbers collide** when branches are cut from the same base. Renumber at merge time, then grep for each number.
- **Never `pueue start --group`** on a force-start group: it wakes every paused task of the group. The governor sends only `pueue start <id>`, and resumes a paused task only through `paused_by_governor`, once.
- **Two "paused" keys in the report JSON:** `paused` lists paused runs (#46); `groups.paused` lists paused queue groups (#47).
- **Order files:** an unknown key in JSON is only noted; in TOML it fails closed and holds every new release. A typo in a TOML order file therefore holds the queue, on purpose.
- **A partial result** holds its followers through the same record as `off-request`; only a reviewer's `REQUEST_CHECK.md` saying met lets them go, also when a retry later ended `ok` (P41).
- **Restart the loop after a config change.** A running `gov shadow` or `gov run` keeps the config it loaded and only says that the file changed.
- **Real-pueue tests** start their own daemon with a temp config and a free port and never touch the machine's queue. Set `TREFOIL_PUEUE_DIR` to a folder with `pueue` and `pueued`.
