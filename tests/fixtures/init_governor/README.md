# Synthetic input for `trefoil init --governor`

Written by hand in the shape of `pueue status --json`. No real queue produced it; paths,
labels and commands are placeholders.

- `pueue-status.json`: four groups. `default` is empty; `codex` has the lane's name; `writers`
  gives no hint in its name, but two of its three task commands call `claude`; `render-farm`
  has `parallel_tasks = 0` (no limit) and calls no agent CLI, so nothing is guessed for it.
