# Synthetic pueue status output

Written by hand in the shape of `pueue status --json`. No real queue produced it.

- `status_all_variants.json`: one task for every status (Stashed with and without a delay, Queued, Running, Paused in both the object and the bare-string form, Locked) and every Done result (Success, Failed with an exit code, Killed, DependencyFailed, FailedToSpawn, Errored), plus a running, a plain and a paused group. Timestamps carry nanoseconds and a UTC offset the way pueue writes them. The `envs` values are fake and must never survive parsing.
