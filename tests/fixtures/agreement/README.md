# Synthetic shadow log and queue status for `gov agreement`

Written by a script in the shape of `.trefoil/governor.jsonl` and `pueue status --json`. No real queue or governor produced them.

- `decisions.jsonl`: shadow ticks every 30 s from 10:00 to 11:00:30 UTC on 2026-01-05, with a stop from 10:29:30 to 10:40 (a restart: every decision is logged again after it). Quiet ticks write an `event: tick` line. One run-mode line and one broken line are there to be ignored.
- `status.json`: the queue at 11:00:30. Tasks 1, 6: shadow released them and they started (task 6 also has an earlier release that was not followed by a start). 2: held for a lock, started anyway. 3, 4, 11: held for free RAM, the lane cap and a hard limit, started anyway (unsafe). 5: released, never started. 7: started during the stop. 8: started between two ticks. 9: released two minutes before the end. 10: an ungoverned group.
