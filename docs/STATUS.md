# Trefoil handoff • 2026-12-16 (integration, hardening, owner's words, crew records, the look check)

Twelve branches, eleven draft pull requests. Nothing here is merged; the lead merges.

## Latest: the owner's v1.2 requirements (#36 to #39, the crew records)

The owner asked for five things; his message is quoted in full in [REQUIREMENTS.md](REQUIREMENTS.md) ("v1.2 owner requirements") and the design is [CREW.md](CREW.md). Four stacked drafts, the first based on `duet/owner-words-1215` (#35), because the entropy check reads the words #35 seals:

| Ask | Pull request | Branch | Decision | What it does now |
|---|---|---|---|---|
| 1. Release storage: delete the rejected first version once the second is accepted | #36 | `duet/crew-1-reclaim` | D52 | `trefoil version add / accept / reject` records versions of a work and his verdicts; a rejected version can go once another version of the same work is accepted. `trefoil reclaim` lists by default; `--apply` deletes and `--trash` moves, each after a one-time code typed at a terminal. Guards: only inside `[reclaim] roots`, never the root, the state folder, `trefoil.toml`, `.git`, a protected pattern, a path the kept version shares, or through a link. A governed task that writes `OUTPUTS.txt` is recorded as a version. |
| 2. A crew channel and a phone view: who is busy, progress, lanes watching each other | #37 | `duet/crew-2-channel` | D53 | `.trefoil/channel.jsonl`: status, note, ask, answer and flag posts. `trefoil channel board` puts each lane's own word next to what the governor recorded and prints a CHECK line where they disagree. `trefoil channel html FILE` writes one self-contained page for a phone (no script, refreshes itself); `trefoil channel serve` is a read-only server, loopback by default, a token required on any other address. |
| 3. Points: accuracy, token conversion, tokens used, goal drift, honesty, backend, frontend, commanding, requirements, creativity, companionship and so on, from production data, not a rigid formula | #38 | `duet/crew-3-score-feedback` | D54 | An evidence ledger with a reason on every line; scores and points computed at read time against the crew's own average, with fading of old evidence and "not enough data" under three observations; one record per model generation. `trefoil score board / why / rate / usage`. Scores are shown and steer nothing. |
| 4. Feedback: other models report a model's serious mistake; right and wrong judgments counted; fewer needless questions to him | #38 | same | D55 | `trefoil feedback report / judge / inbox / stats / digest`. A report counts only after a verdict from the record, a third lane or the owner; reporters get a reliability figure; the inbox holds only what the crew could not settle. |
| 5. Entropy: when the request has been compressed to nearly nothing, compare goal and result, by him or by a check, before going on | #39 | `duet/crew-4-entropy` | D56 | The sealed words become numbered criteria; another lane marks each `met`, `violated` or `dropped` in `GOAL_CHECK.md`; entropy is the weighted share lost. Marks at 0.5 or a lost hard criterion hold the next release with the lost criteria listed; a word count warns, and holds only once its threshold is fitted to production labels. `trefoil entropy criteria / check / request / judge / confirm / drifted / calibrate`. |

**Added to #39 on 2026-12-16, at the owner's word ("加进去"): the look check and reports about a slacking reviewer** (D57, CREW.md section 6 and the new paragraph in section 4; his words are in REQUIREMENTS.md, "Addition to item 5 and item 4"). His example: he asks for a AAA-level game and the work slides into the style of a cheap browser game, which a check of text against criteria does not see.

- `trefoil entropy refs --add FILE ...` seals reference pictures or clips for a sealed request (path and SHA-256 in `.trefoil/references.jsonl`; a changed file is not used).
- `trefoil entropy look-judge` runs the owner's `capture` command, shows his words, the references and the newest shots to the lane under `[entropy.look]`, and records `Look: 0..1` with its `Off:` lines; `look-request` and `look-answer FILE --by LANE` do the same by hand. A look by the lane whose work it is does not count.
- The governor holds every new release under that request while the latest counted look is under the line (0.5) or fell 0.25 from the best so far, names what looks off, and warns that a look is due after three finished tasks. It lifts on a later look above the line or on the owner's `trefoil entropy look-ok`, which becomes the baseline; `look-off` holds. The line is fitted to his own verdicts.
- Feedback kind `lax_review`: any lane reports a reviewer that waved work through; it is in the owner's inbox at once (`[feedback] ask_owner_at_once`). The owner's `drifted`, `confirm`, `look-ok` and `look-off` also judge the lane that had checked, as `review_accuracy` evidence.
- New: `src/trefoil/lookcheck.py`, `tests/test_lookcheck.py` (17). Touched: `entropy.py` (the `look` key), `feedback.py`, `crewhooks.py`, `cli_crew.py`, and `wiring.py` (one import, the gate loaded once per tick, one `look_checks` call, the request file in `REPORT_ONLY_FILES`). `governor.py` is still untouched.

All five write append-only JSON-lines files in `.trefoil/`. `wiring.FinishedTasks` calls `crewhooks.finished` once per finished governed task in run mode; a record that cannot be written becomes a note and never changes an outcome. `governor.py`, `cli_gov.py` and the seat templates are not touched, so these four conflict with #30 to #34 only in `wiring.py` (the import line, one line in `make_evaluate`, one in `FinishedTasks`), `cli.py` (one import, one `register` call), `config.py` (the extension-table list) and the ends of `docs/DECISIONS.md` and `docs/PROPOSALS.md`.

Evidence: `tests/test_reclaim.py` (23), `tests/test_channel.py` (19), `tests/test_scoring.py` (18), `tests/test_feedback.py` (11), `tests/test_entropy.py` (25), offline with the fake queue, a fake judge and synthetic folders. All 16 check runs are green on #36 (7bb5546), #37 (c3342d3) and #38 (1bc83ff); #39 was green on 2034144 before the look check was added; for its present head read its own check runs, this file was written before they ran. On the authoring machine (Linux, Python 3.13, stand-ins for `psutil` and `pynvml`, so 8 tests that need the real packages fail there as they did before this work) the top of the stack shows 1504 passed, 6 skipped, 2 xfailed, with the 17 tests of `tests/test_lookcheck.py` among them.

Needs lead or owner (each pull request has the full list):

- **#36.** Nothing is deleted by default: `on_accept = "plan"` only lists. `"delete"` and `"trash"` are the owner's choice, and both still ask for the typed code unless `confirm = "none"`.
- **#37.** Two ways to the phone: a file in a folder the owner already syncs, or `serve` on the home network with a token in the address. No tunnel, no account, nothing sent out. Which one is his choice; plain HTTP on a LAN is readable by others on that LAN.
- **#38.** Scores are displayed only; letting them choose the lane is P26. Creativity and companionship have a score only when the owner rates them. Token numbers come from `USAGE.json` or `trefoil score usage`; Trefoil reads no vendor account.
- **#39.** Only marks hold. Nobody asks for marks automatically (P29), so until a lane or `trefoil entropy judge` writes `GOAL_CHECK.md` the check only warns. The word count cannot compare Chinese words with an English brief (`unmeasured`).
- **#39, the look check.** It holds by default (`[entropy.look] check = "hold"`), but only for a request that has sealed references and a counted look, so nothing changes until the owner seals references. Which lane looks, with which command, where the shots are and what makes them are his to set; the looking model must be able to open pictures. Trefoil only checks that the looking lane is not the working lane, not that it is another vendor. References are hashed, not copied. The governor reminds and holds, and does not take the look itself (P31). The 0.5 line and the 0.25 fall are starting values. `越权汇报` was read as "report past the reviewer, to the owner"; if the owner meant otherwise, `ask_owner_at_once` is the one setting to change.
- **All four.** The owner's voice (a rating, a final verdict, a confirmation, his own criteria, a post as `owner`, the delete code) is taken only at an interactive terminal: a speed bump, not a proof of identity. The seat templates do not yet tell a seat to post its status or write `OUTPUTS.txt`, `USAGE.json`, the scope line or `GOAL_CHECK.md` (P28).
- **PROPOSALS.md P26 to P31** wait for a decision.

## Before that: the owner's words, handoffs and research (#35, `duet/owner-words-1215`)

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

**Step 3: the owner's v1.2 requirements (#36 to #39).** See "Latest" above. The only processes Trefoil starts there are the judge the owner configures under `[entropy.judge]`, when `trefoil entropy judge` is run, and the capture command and the looking lane's command under `[entropy.look]`, when `trefoil entropy look-judge` is run. The only files it removes are the ones `trefoil reclaim --apply` or `--trash` lists, after the typed code.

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
- #36 to #39: nothing was run against a real queue, a real phone, a real model as judge or a real project's disk; the delete and trash paths were exercised only on pytest's temporary folders. Windows is covered by CI only.
- #37: no push notification and no reply from the phone; the page is read-only.
- #38: no automatic source for creativity or companionship; no MCP tools for posting, reporting or usage (P28).
- #39: the governor does not start a goal check itself (P29); no meaning-based signal (P30).
- #39, the look check: no real model looked at a real picture; the judge and the capture command in the tests are small scripts, and the pictures are a few bytes. No real game build, screenshot tool or clip was used. Whether a given model can open a clip is not checked. The governor does not take the look itself, and references are not copied (P31).

## Open pull requests, in merge order

1. **#29** `duet/integration-1215` into `lead/production-1`. Then close #14, #15, #16, #17, #20, #23, #24, #19, #21 and #22.
2. **#30** (#28), 3. **#31** (#26), 4. **#32** (#25), 5. **#33** (#27), 6. **#34** (#18). Each targets `duet/integration-1215`; retarget to `lead/production-1` once #29 is merged.
7. **#35** (`duet/owner-words-1215`), the owner's words, handoffs and research; same target. It is not in `duet/hardening-combined-1215`.
8. **#36** (`duet/crew-1-reclaim`) into `duet/owner-words-1215`, 9. **#37** (`duet/crew-2-channel`) into #36's branch, 10. **#38** (`duet/crew-3-score-feedback`) into #37's, 11. **#39** (`duet/crew-4-entropy`) into #38's. Merge them in that order after #35, retargeting each to `lead/production-1` as the one below it lands; or merge #39's branch alone, which contains all four.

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
- `crewhooks.finished` runs only in run mode. In shadow mode no version, score, feedback verdict, entropy row or governor post is written, so a shadow-only install shows empty boards.
- Adding a note to every finished outcome breaks tests that compare `outcome.notes` exactly; the score part returns no note for that reason. Keep new parts quiet unless something needs a person.
- The governor reads a finished task's answer from the task folder's report file, not from the queue's log; a test that puts `Request check:` into the fake log sees "not screened".
- A brief quotes the sealed words on one line. Criteria are read from the seal's own text (line breaks kept) so the numbering in `GOAL_CHECK.md` matches `trefoil entropy criteria`; do not split the quoted line instead.
- A `GOAL_CHECK.md` is tied to the brief's fingerprint: any edit to the brief, front matter included, makes it stale. That is intended.
- A look is tied to the fingerprint of the reference set: sealing one more reference makes every earlier look silent for the new set (`unmeasured`), by design. Add references before the first look, or look again.
- The look state is per sealed request and is read from `.trefoil/entropy.jsonl` once per tick; `due` counts `measure` rows, which exist only in run mode.
- The fake queue releases one task per lane per pass, and two briefs with the same first heading trip the duplicate-goal guard; give test briefs different headings.
