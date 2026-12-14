# Quickstart: govern a pueue queue

About ten minutes from a fresh checkout to Trefoil's first decisions on your own [pueue](https://github.com/Nukesor/pueue) queue. Nothing here releases, pauses or stops a task until step 6, and even then Trefoil only releases: it never pauses, kills or restarts a task (D35). [GOVERNOR.md](GOVERNOR.md) is the full design; [the commented example](examples/governor.toml) explains every key.

## 1. What you need (2 minutes)

- pueue with its daemon `pueued` running, and the groups you already use (`pueue group` lists them).
- Python 3.11 or later and [uv](https://docs.astral.sh/uv/) on PATH.
- The agent CLIs you queue (`claude`, `codex`, `gemini`), installed and signed in. Trefoil only looks for them; it does not start them in governor mode.

In the Trefoil checkout:

```sh
uv sync --locked
uv run trefoil --version
```

## 2. Write a starter configuration (2 minutes)

Pick a folder for Trefoil's configuration and state (here `governed`), then let `init` look at your machine:

```sh
mkdir governed
uv run trefoil --project governed init --governor
```

`init` reads `pueue status --json` once and changes nothing in the queue. For each group it asks which lane (agent CLI) feeds it. Press Enter to take its guess, type `claude`, `codex` or `gemini`, or type `-` to leave the group alone. It guesses only from a group's name, or from what most of its task commands call; without an answer, a guess stays a commented line in the file. A group that is not mapped is never touched.

Without a terminal (a script, or an agent's shell), name the groups yourself:

```sh
uv run trefoil --project governed init --governor --map agents=codex --map writers=claude
```

`--pueue PATH` names the pueue executable when it is not on PATH, and `--output -` prints the file instead of writing it. An existing `trefoil.toml` is never replaced.

Open `governed/trefoil.toml` and read it. Every value has a comment saying why it was chosen:

| Key | Suggested from | Rule |
| --- | --- | --- |
| `lanes.<lane>.max_parallel` | the mapped group's `parallel` setting | its current value; 1 when the group has no limit |
| `ram_free_mb_min` | total RAM | 15 % of RAM, at least 2 GB and at most 8 GB: no new task starts below it |
| `gpu_vram_used_mb_max` | the smallest GPU's total VRAM | 85 % of that card; a task that wants a GPU starts only if the used VRAM plus its estimate stays under it. 0 (not checked) when no GPU was read |
| `cpu_avg_percent_max` | nothing machine-specific | 85, averaged over several readings so one spike holds nothing |

When an absolute limit is set, the matching percent threshold is set to 0, because the absolute one replaces it (D34). A reading that failed gives 0 (not checked) and says why; set those by hand.

Check that Trefoil reads the file and finds your CLIs:

```sh
uv run trefoil --project governed doctor
```

## 3. Let tasks say what they need (2 minutes)

The governor finds each task's folder in its command line, `--task-dir DIR` by default (relative to the directory you ran `pueue add` from). In that folder it reads:

- `TASK.md`, the brief. It needs a time box relative to the run's own start, for example `TIME BOX: 45 minutes from the run's own start.`, or the built-in guards skip it (see [GUARDS.md](GUARDS.md)).
- `EFFORT.txt` (optional): the tier, such as `medium`. Without it the planner picks one and says why.
- `RESOURCES.txt` (optional): one per line, such as `slot:engine` or `vram_mb:6000`.

A harmless task to try it with (it only prints its arguments):

```sh
mkdir -p work/first
cat > work/first/TASK.md <<'EOF'
# Say hello

Print a greeting.

TIME BOX: 5 minutes from the run's own start.
EOF
pueue add --stashed --group agents -- echo --task-dir work/first
```

Use one of your mapped groups in place of `agents`.

## 4. Shadow mode first (2 minutes)

Shadow mode decides and logs every task of the mapped groups, and releases nothing:

```sh
uv run trefoil --project governed gov shadow --once
uv run trefoil --project governed gov explain ID      # one task: profile, effort, guards, decision
uv run trefoil --project governed gov status          # the last decision per task
```

Each task is `release` (it would start now), `hold` (with every reason, such as a full lane or low free RAM) or `skip` (a guard refused it until its brief changes). Decisions go to `governed/.trefoil/governor.jsonl`.

Then leave shadow running while your queue works the way it always has:

```sh
uv run trefoil --project governed gov shadow --interval 30
```

## 5. Compare shadow with what really happened

After a few hours of normal work, compare shadow's decisions with the queue's real starts:

```sh
uv run trefoil --project governed gov agreement
```

It lists where shadow would have been stricter or looser than what happened, puts starts that broke a hard cap or a hardware limit first, and ends with a verdict. If `uv run trefoil gov --help` does not list `agreement` in your checkout yet, read `gov status` and the decision log next to `pueue status` instead. Adjust the limits or the guards in `trefoil.toml` until you agree with what shadow would do.

## 6. Run mode

Run mode releases for real, one task per lane per pass, and lowers each mapped group's `parallel` to its lane cap on the first tick. From now on add new work stashed, so only the governor starts it:

```sh
pueue add --stashed --group agents -- your-agent-command --task-dir work/next
uv run trefoil --project governed gov run --interval 30
```

Stop it with Ctrl+C; the queue keeps running what was already started. Go back to `gov shadow` at any time. `uv run trefoil --project governed report` summarizes what finished, what is held and why, and the quota left.
