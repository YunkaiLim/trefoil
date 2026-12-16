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

**Assessment so far.** The shadow decisions were right in every case seen. Trefoil is not ready to replace the release script yet: that waits for the agreement report and for #43, #44 and #45.
