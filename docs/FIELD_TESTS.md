# Field tests

Trefoil has only just started running against a real queue, and it is still being optimised. This page keeps the results of each field test: what worked, what did not, and what is not measured yet. Problems found in the field become issues, and each one is fixed with a guard and a test.

## 2026-12-16: governor shadow mode on a working queue

**Setup**
- A Windows 11 workstation with one NVIDIA GPU (16 GB) and 64 GB of RAM, running pueue 4.0.5.
- Four governed queue groups on three lanes: one Codex lane (cap 3) and two Gemini lanes (cap 2 each), run through Antigravity.
- An existing release script stayed in charge of the queue.
- Trefoil ran in shadow mode only: it read the queue every 60 seconds, logged its decisions and released nothing. The build was `lead/import-1216`.
- One shadow tick was run by hand first. The background shadow run started 13 minutes later, so the log has a 13-minute stretch with no shadow tick.
- The config file was changed (the Gemini lanes' command) about a minute after the background run had loaded it, and the run was not restarted. Trefoil said so in a config note ("restart it to use the new file"), so the afternoon ran on the config as first loaded. That change does not affect shadow decisions, but the run should have been restarted.

**What worked**
- **Tests.** The suite on this machine collected 1766 tests: 1756 passed, 8 were skipped for environment reasons and 2 failed as expected (the `xfail` tests of P20 and P21). The 6 integration tests against a real pueue daemon passed with pueue 4.0.5. (The output of that run was not kept.)
- **Decisions on the first ticks.** The queue held about 2,000 finished tasks, and Trefoil classified the recent ones.
  - On the manual first tick (22.6 GB of RAM free), it held the four waiting tasks of a group the owner had paused, a custom guard rule held the two of them the lead had parked for another worker, and twelve tasks the owner had paused by hand were left alone and not counted against any cap.
  - On the background run's first tick, 13 minutes later (11.4 GB free), the RAM check held those four tasks: each carried a 6 GB estimate from an inference rule, against an 8 GB minimum. Delayed quota copies were skipped, and the hold said when the queue would start them.
- **Safety.** It changed nothing in the queue.

**What did not work yet** (each is an issue)
- #41: a retry shares the task folder, so an earlier run was shown with a later run's answer file. Also, a wrapper's exit codes (e.g. 20 = quota) are not known.
- #42: arena bots have no memory limit on Windows.
- #43: the newest checks default to holding. After an upgrade they would hold briefs that already carry an owner's verbatim request that was never sealed, or that say `origin: owner`. Briefs with neither are not held.
- #44: before Trefoil was started, a daemon restart started twelve `Queued` tasks at once, in a group whose parallel was above the lane cap. Shadow mode prints a config note when a group's parallel is above its lane cap, but it does not warn about `Queued` tasks behind it, and `doctor` does not show it.
- #45: the release script's order file (reason per entry, predecessors, a held list) cannot be read, so the takeover comparison cannot judge ordered work yet.
- Fixed during the test: `doctor` said "Queue: empty" while the external queue held about 2,000 tasks, and it suggested an Antigravity lane that was already set up.

**Not measured yet**
- Agreement with the release script (`trefoil gov agreement`). It needs a day of real releases, and those started in the afternoon (see below).
- Run mode, quota resume and the effort planner on this queue.

**Afternoon update (same day, about 5 hours of shadow while the release script really ran work).**
- `trefoil gov agreement --since` the start of the window: 23 tasks of governed groups really started. 15 could be compared, and **0 agreed**. The other **8 were not judged**: the queue started them between two ticks, before shadow had decided on them at all. Shadow would have released no task at all that afternoon.
- **10 of the 15** were held because the heavy group was paused (#47). The owner keeps that group paused on purpose and force-starts one task at a time, because resuming the group wakes every paused task at once. Trefoil reads a paused group as "start nothing". Two of the ten were also over the VRAM ceiling, and one also hit the rework-round guard.
- **The other 5** were listed as "reality was unsafe": shadow had held them because a Gemini group was full (2 of 2). That was a mistake of the comparison report itself (#48). Each time, a task of the group ended and the queue started the next queued task about 0.1 s later, between two shadow ticks. The real cap never went above 2. Three of the five also hit the rework-round guard. A fix with tests is on this branch; the afternoon's report has not been run again with it yet.
- **Limits that were too strict or hit the wrong tasks.**
  - The VRAM holds came partly from an inference rule that was too broad. It matched a boilerplate line about a shared GPU lock, and the word "renders", in briefs with no GPU work, so those tasks were given a GPU estimate. The 6 GB VRAM ceiling on a 16 GB GPU was also too strict.
  - The rework-round guard asked for an owner approval file before round 3 and later rounds. That guard pointed at real waste: the same day, those image jobs were at rounds 5 to 7 before the lead changed the method.
- **Partial work counted as done (#46).** Twelve tasks were paused for about 2.3 hours and then resumed. 10 of the 12 wrote a done file whose first line says partial, and Trefoil counted all 10 as `ok`.
- **Noise (#49).** The same holds were logged and printed again every minute, because a live VRAM number is part of the key that should keep an unchanged hold from repeating. The hourly report also called two delayed copies "held".
- **What worked.** The idle alert fired five times when a Gemini lane sat empty for 10 minutes, and the lane really was idle while waiting for reviews. The loop kept running for the whole window, about one tick every 62 seconds; the longest gap was 74.5 seconds, at the tick that wrote the first report.
- **Failures.** Three failed runs were classed `unknown`: two quota stops of a wrapper, and one launcher that refused a task file not named TASK.md (#41).

**Corrected after an independent audit.** The first afternoon version of this page said that some ticks took up to 4 minutes. They did not: hardware reading rows are written only when the reading changes, and the gaps between those rows were read as slow ticks. It also put the five "unsafe" starts down to a lane cap that the release script raises with free RAM, counted 8 rather than 10 starts for the paused group, put the RAM hold and the delayed copies on the manual first tick, and left out the starts that were not judged, the partial done files, the 13-minute gap and the config change.

**Assessment so far.** The decisions Trefoil makes are mostly safe, but it is **not ready** to replace the release script. Today it would have stalled the queue completely (#47), it counted partial work as done (#46), its limits and inference rules need tuning against the owner's real setup, and its own agreement report misjudged handovers between two ticks (#48). Next: fix #43, #44, #45, #46, #47 and #49, review the #48 fix, tune the thresholds and the inference rules, restart the shadow run after every config change, then run another shadow day and repeat the agreement report.
