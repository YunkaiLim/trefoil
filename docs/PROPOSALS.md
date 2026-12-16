# Proposals

Ideas and suggested changes to the requirements go here, one per section, with the reason.

## P1. Assign outcomes, model profiles and domain packs to a milestone

**Observed.** "Core concepts" says v1 records outcomes per lane, role and task type (section 2), has model profiles (section 2), and "ships the pack mechanism and one example pack" (section 9). None of the three appears in the M1 to M4 list or in the v1 definition of done.

**What was done meanwhile.** Outcome recording is part of M1, because it is one table written by the runner. Model profiles and domain packs are not built; they are listed under "Not done" in `STATUS.md`.

**Proposal.** Add outcomes to M1 explicitly. Add model profiles to M2 (they are rules with a reason, a check and an expiry, which is what the hygiene check already reasons about). Add the pack mechanism and the example pack as M5, after the canary analyzer, since a pack bundles tools (M3) and canary tasks (M4).

## P2. Add `task_type` to the task card field list

**Observed.** Outcomes are recorded "per lane, role and task type", but the card has no task type.

**What was done meanwhile.** Cards accept an optional `task_type` (default `general`). See D9.

**Proposal.** List `task_type` in the card definition, and decide whether it is free text or a configured vocabulary (routing suggestions after v1 will work better with a fixed vocabulary).

## P3. Define the unit of a quota window

**Observed.** "Don't start a long job that is likely to hit the limit" needs a unit for the limit and a size for the job. Vendors count messages or tokens with changing rules, and no official CLI is known to print remaining quota in a documented non-interactive way.

**What was done meanwhile.** Windows are budgeted in minutes of agent wall-clock time that Trefoil itself spent (`budget_minutes`), and a card's `quota.max_minutes` is its size estimate. `AgentAdapter.read_usage()` exists for real figures and returns nothing in v1. See D6.

**Proposal.** Confirm minutes as the v1 unit, or name the official command per vendor that Trefoil may call to read usage. Until one is named, "where a vendor's official CLI exposes usage, read it that way" cannot be implemented without guessing at undocumented output.

## P4. Let a card state what a job needs

**Observed.** The hardware guard must predict whether starting a job "would push past configured thresholds", but a card only has a resource class.

**What was done meanwhile.** Config holds one estimate per resource class (`hardware.estimates`). See D5.

**Proposal.** Allow an optional `needs:` block on the card (`gpu_vram_mb`, `ram_mb`) that overrides the class estimate. A 4 GB image model and a 20 GB local LLM are both `gpu-heavy` but should not be admitted under the same assumption.

## P5. A Windows CI job as standing evidence

**Observed.** The definition of done says `uv run pytest` passes on Windows 11 with no GPU and no vendor CLIs. Development sessions for AI agents often run on Linux, so that claim cannot be checked there.

**What was done meanwhile.** Nothing was added to the repository; code avoids POSIX-only APIs and the tests avoid POSIX-only assumptions.

**Proposal.** Add a GitHub Actions workflow that runs `uv run pytest` on `windows-latest` (and `ubuntu-latest`). Hosted runners have no GPU and no vendor CLIs, which is exactly the condition in the definition of done. Not added because it is not in the requirements and it changes how the repository behaves on push.

## P6. Name the official CLI for the third lane

**Observed.** The requirements say "Gemini CLI or Antigravity CLI".

**What was done meanwhile.** The `gemini` adapter targets Gemini CLI (`gemini`), and any lane's command can be overridden in config.

**Proposal.** State which one is the default for v1, and whether Antigravity CLI should get its own adapter.

## P7. An explicit priority on task cards

**Observed.** "Fill leftover quota with low-priority jobs" implies a priority, but cards have no such field.

**What was done meanwhile.** `quota.window_policy: backfill` marks a job as leftover-filler. Other jobs run in submit order.

**Proposal.** Decide whether a general `priority` field is wanted, or whether `backfill` is enough for v1.

## P8. Say which thresholds stop which jobs

**Observed.** "Don't admit new jobs when VRAM, RAM or GPU temperature would go past configured thresholds" does not say whether a hot GPU should also stop a `light` job that never touches the GPU.

**What was done meanwhile.** The sentence is read literally: while any threshold is crossed, no new job of any class is admitted, and the hold reason names the reading.

**Proposal.** Decide whether VRAM and GPU temperature should only hold `gpu-heavy` jobs (and RAM hold everything), so a cooling GPU does not stop text-only work.

## P9. Define "no longer needed by newer models"

**Observed.** The registry should flag tools "no longer needed by newer models", but nothing says how a newer model is recognised or what counts as not needing a tool.

**What was done meanwhile.** `trefoil tools review` flags a tool as `superseded` when the model that first appears latest in the mined transcripts has at least `superseded_min_sessions` sessions (default 5) and never ran the tool's sequence. It only flags.

**Proposal.** Confirm this reading, or name the signal to use instead (for example a model release list in config, or the tool's own usage dropping after a model change).

## P10. Decide whether Trefoil should register its MCP server with the CLIs

**Observed.** The server must be "usable by all three CLIs", but each CLI keeps MCP servers in its own settings file and the requirements do not say whether Trefoil may edit those.

**What was done meanwhile.** `trefoil mcp config` prints the server entry; the user adds it to each CLI.

**Proposal.** If automatic registration is wanted, say so and name the supported way per CLI, so Trefoil only ever calls documented commands.

## P11. Let mined sequences include shell constructs and failed steps

**Observed.** Real sessions are full of `cd dir && command`, pipes into `head`, and test runs that fail before they pass. Tools run without a shell, so none of these are mined today.

**What was done meanwhile.** Such commands end the sequence they sit in (see D22).

**Proposal.** Decide whether v1.x should split simple `a && b` chains into steps and treat `cd` as a per-step working directory, and whether a sequence that ends in a failing test run should still become a tool.

## P12. Confirm the canary task set and where recorded settings come from

**Observed.** The requirements name one canary task as an example and ask to "record the model identifier and settings", but the official CLIs do not report sampling settings, and not always the exact model identifier.

**What was done meanwhile.** Two more tasks were added in the same style (see D29). `canary run` records the lane, the adapter, the sample count and the model identifier from `--model` or the lane's configured model (`unknown` otherwise); `canary score` records whatever `model` and `settings` the answers file states.

**Proposal.** Confirm or replace the two added tasks, and say whether the model identifier should be read from the CLI's own output where the CLI offers it.


## P13. Readings the guards module took (v1.1)

**Observed.** The governor-mode brief left these open.

**What was done meanwhile.**
1. Approval files are `ROUND_OK.txt`, `RESTART_OK.txt`, `PREMIUM_OK.txt`, `FAILOVER_OK.txt` and `PUBLIC_OK.txt` (`guards.APPROVAL_FILES`). A guard sees only the folder listing, so it cannot tell who wrote the file.
2. A restart is two `cancel` events of the same goal (or folder family) inside 24 hours. A failed run that is retried is not a restart.
3. The round number comes from `profile.round`, the folder name (`_r3`, `round-3`) or the brief (`Round: 3`). The card field `rounds` is a limit inside one job, not the package round.
4. `max`, `ultra` and `persistent` need `PREMIUM_OK.txt` by default; premium models are empty by default.
5. After a clean exit only the final answer is searched (declines, punts, and a short answer that is itself a quota or filter message).
6. Pushing a branch is not a public action by default; a project can add a `brief_regex` rule.

**Proposal.** Confirm or replace each reading. For 1, either keep approval file names out of every lane's write list, or require the file to predate the task's release.

## P14. Readings the seats, lint and routing modules took (v1.1)

**What was done meanwhile.**
1. A lane's own refusal with no class, or with class `fit` or `capacity`, is rerouted. A `hard-limit` decline, or a match on a `[policy]` pattern, blocks the card in every lane, including a hard limit a lane claims that `[policy]` does not list, until the owner revises the card or the limits.
2. An answer that shows a technical limit with evidence is recorded as `limit`: that lane is not asked again for the card, but it does not count as a decline.
3. The routing score is `(passed + 1) / (runs + 2)` over the last `recent` outcomes (default 20) per lane and category; an untried lane scores 0.5; ties go to more runs, then the earlier candidate.
4. The hard-limits block is always appended; with no limits it says so in one line.
5. Lint rule TF01 skips paths in Done, Report, Time box and Before-you-start sections, write targets, the `seats/` protocol files and known outputs. An absolute path outside the root is a warning.
6. The blocker file is `NEEDS_LEAD.md`; "lead" means the commander seat.
7. Rules BL04, BL12, BL16, BL17, BL20, BL30 and BL36 need data outside the brief and are left to review (`seats/LINT.md` says why).
8. "Standing decision contradicted" is not built: it needs a log of standing decisions (key to value) and card fields to compare, for example a `[seats.decisions]` table checked by a lint rule that cites the decision id.

**Proposal.** Confirm or replace each reading, and decide whether item 8 is wanted.

## P15. Governor-mode readings taken at integration

**What was done meanwhile.**
1. On the governor's very first run, tasks that have already finished are only marked as seen. Old failures do not hold lanes or write proposals.
2. A clean exit of an external task counts as `passed` for routing, because governor mode has no gate evidence of its own. Quota, cancellation, lock waits, network errors and content filters are not routing outcomes.
3. Guards judge an external task at its submission time (history before it, `now` = its creation time), so a verdict does not change from tick to tick.
4. In run mode the planner's tier is written to `EFFORT.txt` before the release; shadow mode only reports it.
5. A quota failure holds the lane until its window ends, else its `cooldown_minutes`, else 15 minutes, the same rule as the built-in worker. The reset time a vendor prints is shown, not parsed.

**Proposal.** Confirm these, or say which ones to change. Item 2 in particular could instead require a done marker (`DONE.txt` newer than the start) before a run counts as passed.

## P16. The instant CPU threshold next to the average

**Observed.** `cpu_percent` (default 90) still checks the latest single sample next to `cpu_avg_percent_max`, so one spike can hold a release. D34 says one sample is noise.

**What was done meanwhile.** Nothing changed; the example configuration sets `cpu_percent = 0` and uses the average.

**Proposal.** Make the governor compare the average only when `cpu_avg_percent_max` is set, or change the default of `cpu_percent` to 0.

## P17. Write roots for sandboxed lanes, and empty outputs

**Observed.** Some agent sandboxes can write only inside the job's own folder. A brief that asks such a lane to write elsewhere ends with "done" and a request for a person to copy files. Separately, a job can write its done marker and leave its declared output folder empty.

**Proposal.** A lane option `writable_roots` (default for sandboxed lanes: the job folder), a guard `write-target-outside-sandbox` that refuses a card whose outputs are outside those roots unless it declares an `install` mapping (`[{from, to}]`, applied by Trefoil after the gate, copying with a backup, logged), and a gate check `outputs_non_empty` so that a done marker with an empty output folder is `needs-work`.

## P18. Make quota last until a date, and cap premium work per lane

**Observed.** The owner sometimes needs a lane's balance to last several days, and wants at most a few jobs at a premium tier at once. The planner sees only the current window, and no cap counts premium jobs.

**Proposal.** A lane option `quota_must_last_until` (ISO time) with a longer-term balance per lane (remaining minutes and burn rate), from which the planner lowers non-critical tiers when the burn rate would empty it early; and `[effort.lanes.<lane>] max_parallel_premium`, checked in `scheduler.cap_reasons` with `effort.resolve_model(...).premium` for each running job.

## P19. Use the v1.1 modules in the built-in worker

**Observed.** Governor mode uses effort, guards, failures and routing; `trefoil submit` and `trefoil run` do not yet.

**Proposal.** At submit: choose a missing tier with `effort.tier` and store its reasons, refuse on `effort.effort_problems`, `effort.streak_check` and `effort.fallback_check`, evaluate guards, lint seat briefs, and refuse a card `routing.blocking_limit` blocks. At claim: `effort.resolve_model` (hold without the approval file), and `FullPower.effective_effort`. After a run: `failures.classify` instead of substring matching (the default exhaustion list holds a bare `429`), routing outcomes after the gate, and the executor's preflight check. Optional card fields `allowed_writes`, `same_effort_reason`, `why`, `origin`, `owner_request`, `subject`, `kind` and `siblings` would let cards carry what governor mode reads from front matter.

## P20. Let a task that wants a GPU take the gpu-heavy slot

**Observed.** In governor mode the resource-class caps in `[limits]` are not read; the governor's capacities are `[resources.slots]`, where `gpu-heavy` defaults to 1. A task takes that slot only when it declares `slot:gpu-heavy`. A task that wants a GPU only through `vram_mb:N` (or the `gpu` flag) is checked against free VRAM but takes no slot, so two such tasks run together whenever VRAM allows. REQUIREMENTS.md says two `gpu-heavy` jobs run one after the other. The critique pass pins this with a strict-xfail test (`test_a_vram_amount_alone_takes_the_gpu_slot`).

**Proposal.** Either count every task whose `Demands.wants_gpu` is true against the `gpu-heavy` slot, or say in GOVERNOR.md section 3 that only a declared `slot:gpu-heavy` serializes GPU work and that `[limits]` applies to the built-in worker only. The first is safer; the second keeps two light GPU jobs able to share a large card.

## P21. Measure the warm-up on a monotonic clock

**Observed.** A task counts as warming while `now - task.start < warmup_seconds`, on the wall clock. When the system clock steps forward between two ticks (a time sync step, or a resume with a corrected clock), a task that started seconds ago stops warming, its declared RAM and VRAM leave the projection before the reading shows them, and the next task is released past the free-memory floor. A backward step is safe (the task warms longer). Strict-xfail test: `test_a_just_started_task_keeps_its_warming_estimate[clock-steps-forward]`.

**Proposal.** Give `Governor` an injectable monotonic clock (default `time.monotonic`), record the monotonic time when it first sees a task running (or releases it), and count the task as warming while either clock says it started less than `warmup_seconds` ago. Tests would pass a monotonic clock tied to `ManualClock`.

## P22. Keep `gov run` alive when one tick raises

**Observed.** `_gov_loop` catches `OSError` from the full-power sweep and from the periodic report, but an exception raised inside `governor.tick` (a bug, or an unexpected value from the queue) ends `gov run`. Nothing is killed, but nothing is released either until someone restarts it.

**Proposal.** Catch `Exception` around `governor.tick`, log one error tick to `governor.jsonl` with the exception text, sleep and go on; stop only after the same error on N ticks in a row, with a clear message.

## P23. Readings taken for paused and resumed tasks

**Observed.** Three readings of D35 ("release only") that the code takes and the documents leave open:

- A task paused on the governor's behalf is resumed with no guard, hard-limit, `after` or dependency check (GOVERNOR.md says the guards are not run again). A hard limit added to `[policy]` after the task was first released does not stop its resume.
- A paused task the governor leaves alone (not in `paused_by_governor`) is not counted against lane, account or group caps, since it does not run. When the owner resumes it by hand, the lane can be over its cap until a task ends.
- A hard-limit decline recorded in `routing.jsonl` is tied to the task folder, so a new task that reuses the folder name inherits the refusal.

**Proposal.** Decide each one in DECISIONS.md. The safer readings are: check `[policy] hard_limits` again before a resume; count a paused task that is not the governor's against caps in a note only; tie a decline to the folder and its brief's hash.

## P24. Readings the critique pass left as they are

**Observed.**

- The warm-up projection adds only declared amounts (`ram_mb`, `vram_mb`, or the `gpu-heavy` estimate for a GPU task with none). A task that declares nothing adds nothing while it warms.
- A pueue task in the `Stashed` state with an `enqueue_at` time is started by pueue itself at that time, so it skips every check. The governor adds such a task only as an opt-in quota copy (D41), and not where an order file or an `after` list applies (D43); any other is the owner's or another tool's.
- A copied hard-limits marker block keeps its bullet lines exempt from the hard-limit search (the fix in this pass only exempts a block whose lines are the generated sentences and bullets). A forged bullet that is itself a limit's text is still read as the block.
- The governor does not count a paused task against its group's parallel setting. Whether pueue does was not checked; the integration tests could check it against a real daemon.

**Proposal.** For the marker block, store a hash of the limit texts in the marker and exempt the block only when the hash matches the current `[policy] hard_limits`. For the others, either document them in GOVERNOR.md or add a check, after the lead decides.

## P25. Make `gpu_probe = "auto"` the default

**Observed.** The default probe is `nvml`. On a Linux machine with an AMD card, or on macOS, the default reads no GPU, so GPU work with a VRAM limit waits until the owner finds `gpu_probe` in [HARDWARE.md](HARDWARE.md).

**What was done meanwhile.** `auto` exists and is opt-in; the default stays `nvml`, so nothing changes for a configuration that does not set it. `trefoil doctor` names the probe and why, and on macOS suggests `none` or `auto`.

**Proposal.** Make `auto` the default. On Windows with NVIDIA it picks `nvidia-smi` instead of `nvml` (both read the same card); everywhere else it reads what is there or, on macOS, turns GPU checks into a note.

## P26. Let scores take part in choosing the lane

**Observed.** The scores of CREW.md section 3 are shown on the board and the phone page and change nothing. A model is not motivated by a number; what a score can change is which lane gets the next task of a kind.

**Proposal.** An opt-in `[routing] prefer = "score"`: among the lanes a category already allows (and only those), order candidates by the score on the category's skill dimension, when at least two of them have enough data and their confidence intervals do not overlap. Keep the owner's listed order otherwise. Log the scores that decided next to the routing decision. Not built because it changes who does the work, which the owner has not asked for in words.

## P27. Learn the dimension weights from the owner's own verdicts

**Observed.** The overall score weights each dimension by the owner's setting (default 1) and by the amount of evidence. Which dimensions actually predict that the owner accepts a result is measurable once versions carry verdicts.

**Proposal.** With enough accepted and rejected versions, fit the weights to those verdicts (a regularised logistic fit on per-task dimension evidence) and show them next to the configured ones; apply them only if the owner turns that on.

## P28. Crew records over MCP, and the status line in the seat templates

**Observed.** Lanes post to the channel, file feedback and record usage through the `trefoil` command. Agents that reach Trefoil over MCP have no tool for these. The seat templates do not yet ask a seat to post its status or to write `OUTPUTS.txt` and `USAGE.json`.

**Proposal.** Add MCP tools `channel_post`, `feedback_report` and `score_usage` (never the owner's verdicts or ratings). Add one line per template once the open hardening PRs that also touch the templates are merged.


## P29. Let the governor ask for a goal check by itself

**Observed.** A brief the word count marks high, or cannot measure, needs another lane's marks. Today someone runs `trefoil entropy judge FOLDER`, or a lane answers `GOAL_CHECK_REQUEST.md`. The governor only reads the result.

**Proposal.** When a brief is high or unmeasured and has no valid check, let the governor add one small checker task for a different lane (as it adds a reroute copy, D50), with a cap per day. It spends another lane's tokens without the owner asking each time, so it is his decision; it also needs the seat-template line for `GOAL_CHECK.md`.

## P30. A meaning signal next to the word count

**Observed.** The word count cannot compare a Chinese request with an English brief, and reads a faithful rewording as partial loss.

**Proposal.** Allow an optional local embedding command under `[entropy.embed]` that returns one vector per text; use cosine similarity per criterion where it is configured, and keep the word count as the fallback. It adds a dependency the owner has to choose and a model that has to be on the machine.

## P31. Let arena results into the score ledger, opt-in

**Observed.** D54 keeps scores to production evidence, so the arena feeds nothing (D62). A new model generation has no production record on its first day, and the arena is the only data there is.

**Proposal.** An `[arena] feed_scores` switch that writes one evidence line per finished contest into the score ledger under its own source name and a low weight, so `trefoil score why` can show it apart. It changes what a score means, so it is the owner's decision.

## P32. A smoke match when a bot is handed in

**Observed.** A hand-in is checked as text only. A bot that passes the check and crashes on its first decision is found out at `play`, after the round is used.

**Proposal.** Run one match against the random baseline at acceptance and reject a bot that crashes or times out on every decision. It gives a lane a free look at whether its bot runs, which is information the other lanes do not get from a rejected size check; hence a decision.

## P33. A deeper analysis than one step

**Observed.** The referee's analysis looks one action ahead with the game's own evaluation. It flatters cautious play and misses plans that pay off later.

**Proposal.** Rollouts with the greedy baseline from each legal action on analyzed seeds, with a budget per match. It makes `play` several times slower.

## P34. Private variants, so a public game cannot be learned by heart

**Observed.** Rules, engines and baselines are public in this repository. A later model may have seen them in training, and then a good bot shows memory, not reasoning.

**Proposal.** A variant file the owner keeps outside the repository (shifted numbers, renamed actions, a changed rule or two per game) applied at `prepare` and `play`, with the report showing the public and the private result side by side: a lane that drops sharply on the variant was leaning on memory.

## P35. Run the rendering comparison in a headless browser

**Observed.** `arena render page` has to be opened by a person; its measurements stay on the screen.

**Proposal.** Where a browser with a headless mode is installed, let a command open the page, wait for the measurements and write them to the arena ledger. It starts a process Trefoil does not start today.

## P36. Keep the results of old rounds, and a memory limit on Windows

**Observed.** Every `play` replays the older rounds' bots against the baselines, although neither changed. On Windows a bot has a clock and no memory limit.

**Proposal.** Reuse a finished table when the bot file, the engine version and the seeds are the same; and limit a bot's memory on Windows with a job object.

**Taken up in part.** The memory limit on Windows is D79 (issue #42). Reusing finished tables is still open.

## P37. Seeds balanced by kind of market

**Observed.** The default 20 seeds of `market` hold 13 spliced, 5 mixed and 2 real markets. A per-kind figure from 2 matches says nothing.

**Proposal.** Draw the kind by position in the run instead of by seed alone (for example every fourth seed real, every fourth mixed), or raise the default seeds for this game. The owner's "some rounds fully real" does not fix a share.

## P38. More ways to see help across the camps

**Observed.** The collusion table counts one pattern: a paid lift followed by the other camp getting out of a loss. Standing aside, not shorting what the farmers hold, or a slow lift under the threshold are not seen.

**Proposal.** Add a second reading that needs no pattern: compare each pair's joint result with the same two bots' results against baselines only, per seed, and show the excess. And count "the banker held a down hint on a stock a farmer holds and did not short it".

## P39. Feed a lane's placement into the points ledger as a starting point

**Observed.** The owner's line makes the arena the interview and the points ledger the training. Today the two do not touch (D62, P31).

**Proposal.** When a lane has no production record yet, let the governor show the arena's placement next to its empty score, clearly marked as an interview result, and stop showing it once real evidence exists. Still steering nothing by itself.

## P40. Let the governor take the look at checkpoints, and keep copies of the references

**Observed.** The look check (D73) holds and warns, but someone has to run `trefoil entropy look-judge`, or a lane has to answer `LOOK_CHECK_REQUEST.md`. The governor says "look check due" after three finished tasks and does nothing more. References are kept as path and hash: if the owner moves or edits a file, the look check stops until he seals again.

**Proposal.** (a) When a look is due, let the governor add one small task for the looking lane that runs the capture command and the look, with a cap per day, as P29 proposes for goal checks. It starts the owner's build and spends another lane's tokens without him asking each time, so it is his decision. (b) Optionally copy sealed references into `.trefoil/references/` under their hash, with a size limit, so a moved file does not stop the check. (c) Optionally require that the looking lane is from another vendor than the working lane, read from the two lanes' `adapter` in config.

## P41. Let a later attempt release what waits for a superseded one, and use the run window everywhere

**Observed.** D76 links retries that share a task folder and lists a failed attempt that a later one made good as superseded. Tasks that wait for the earlier attempt by its queue id still wait for that id: a `partial` attempt keeps them held until a reviewer's `REQUEST_CHECK.md` says met, even when a later attempt ended `ok`. The v1.2 records at the finish (`OUTPUTS.txt` versions, the usage file, the entropy check file) still read only files newer than the run's start, not the full run window.

**Proposal.** (a) Count a later attempt of the same work that ended `ok` as the success of an earlier one for `after` lists and queue dependencies, said in the hold reason when it applies; it changes what is released, so it is the owner's decision. (b) Read the crew records of the finish through the same run window as the answer files.
