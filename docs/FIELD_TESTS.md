# Field tests

Trefoil has only just started running against a real queue, and it is still being optimised. This page keeps the results of each field test: what worked, what did not, and what is not measured yet. Problems found in the field become issues, and each one is fixed with a guard and a test.

## 2026-12-16: governor shadow mode on a working queue

**Setup**
- A Windows 11 workstation with one NVIDIA GPU (16 GB) and 64 GB of RAM, running pueue 4.0.5.
- Four governed queue groups on three lanes: one Codex lane (cap 3) and two Gemini lanes (cap 2 each), run through Antigravity.
- An existing release script stayed in charge of the queue.
- Trefoil ran in shadow mode only: it read the queue every 60 seconds, logged its decisions and released nothing. The build was `lead/import-1216`.

**What worked**
- **Tests.** The suite on this machine collected 1764 tests: 1756 passed and 8 were skipped for environment reasons. The 6 integration tests against a real pueue daemon passed with pueue 4.0.5.
- **Decisions.** On the first tick the queue held about 2,000 finished tasks. Trefoil classified the recent ones and made the holds the owner intended:
  - The tasks of a group the owner had paused were held.
  - The RAM estimate was right: an engine job estimated at 6 GB, with 11 GB free and an 8 GB minimum, was held.
  - A custom guard rule held a task the lead had parked for another worker.
  - Delayed quota copies were skipped, and the hold said when the queue would start them.
  - Twelve tasks the owner had paused by hand were left alone and not counted against any cap.
- **Safety.** It changed nothing in the queue.

**What did not work yet** (each is an issue)
- #41: a retry shares the task folder, so an earlier run was shown with a later run's answer file. Also, a wrapper's exit codes (e.g. 20 = quota) are not known.
- #42: arena bots have no memory limit on Windows.
- #43: the newest holding checks default to holding, which would block every existing brief after an upgrade.
- #44: shadow mode did not warn that queued work sat behind a group parallel above the lane cap. A daemon restart then started twelve tasks at once.
- #45: the release script's order file (reason per entry, predecessors, a held list) cannot be read, so the takeover comparison cannot judge ordered work yet.
- Fixed during the test: `doctor` said "Queue: empty" while the external queue held about 2,000 tasks, and it suggested an Antigravity lane that was already set up.

**Not measured yet**
- Agreement with the release script (`trefoil gov agreement`). It needs a day of real releases, and those started in the afternoon.
- Run mode, quota resume and the effort planner on this queue.

**Afternoon update (same day, about 5 hours of shadow while the release script really ran work).**
- `trefoil gov agreement --since` the start of the window compared 15 real starts: **0 agreed**. Shadow would have released no task at all that afternoon.
- **8 of the 15** come from one design gap (#47). The owner keeps the heavy group paused on purpose and force-starts one task at a time, because resuming the group wakes every paused task at once. Trefoil reads a paused group as "start nothing".
- **7 of the 15** were holds on limits that the real queue passed anyway:
  - the GPU-memory estimates were above the configured 6 GB ceiling;
  - the Gemini lane cap was held at 2, while the release script raises and lowers it with free RAM;
  - the rework-round guard asked for an owner approval file before round 3 and later rounds. That guard pointed at real waste: the same day, those image jobs needed four failed rework rounds before the lead changed the method.
  
  These are partly owner tuning (thresholds, scaled caps) and partly correct strictness.
- **What worked.** The idle alert fired five times when the Gemini lane sat empty for 10 minutes, and the lane really was idle while waiting for reviews. The loop kept running for the whole window. Some ticks took up to 4 minutes instead of 1.
- **Failures.** Three failed runs were classed `unknown`: two quota stops of a wrapper, and one launcher that refused a task file not named TASK.md (#41).

**Assessment so far.** The decisions Trefoil makes are mostly safe, but it is **not ready** to replace the release script. Today it would have stalled the queue completely (#47), and its limits need tuning against the owner's real setup. Next: fix #43, #44, #45 and #47, tune the thresholds, run another shadow day and repeat the agreement report.
