# Trefoil

[![CI](https://github.com/YunkaiLim/trefoil/actions/workflows/ci.yml/badge.svg?branch=lead%2Fproduction-1)](https://github.com/YunkaiLim/trefoil/actions/workflows/ci.yml?query=branch%3Alead%2Fproduction-1)

[简体中文](README.zh-CN.md)

> **5道测试是面试题，量化积分是培训，工作责任是员工制。**
>
> The owner's guiding line, in his words. In English: the five arena tests are the interview, the points ledger is the training, and each seat answers for its work the way an employee does. It holds together because every lane is handed the owner's original instruction, any lane can report another's overreach or mistake, and the points ledger counts what was reported, refined or caught as units. See [the arena guide](docs/ARENA.md) and [the requirements](docs/REQUIREMENTS.md).

Trefoil queues Markdown tasks for several AI coding CLIs on one computer. A local worker checks resource limits, runs one lane per task and records the results of independent evidence checks in SQLite. The project also includes handoff packets, a project map, a rule-file linter, transcript mining, MCP tools and a simulation-based canary.

**Current status** — The queue and CLI work with local test adapters on Windows. Real vendor flags, permission settings and usage reporting still need checks against your installed CLI versions. See [the handoff](docs/STATUS.md) for tested paths and remaining gaps.

## Try a first card

Start in a source checkout with [uv](https://docs.astral.sh/uv/) on PATH. Trefoil needs Python 3.11 or later. Run `uv sync --locked` to install the project and its locked dependencies in a local environment. Git enables diff gates and map history. A GPU and vendor accounts are optional for this example.

Use a new folder named `first-project`. The example uses the built-in fake adapter. It starts no vendor process. The gate checks the card itself, so this exercises the queue and evidence path without spending quota.

### Windows PowerShell

```powershell
uv sync --locked
New-Item -ItemType Directory first-project
@'
[lanes.demo]
adapter = "fake"
'@ | Set-Content -Encoding ascii first-project/trefoil.toml
@'
---
goal: Verify the first card exists
lane: demo
resource_class: light
done_when:
  - file_exists: first.md
---
'@ | Set-Content -Encoding ascii first-project/first.md
uv run trefoil --project first-project doctor
uv run trefoil --project first-project submit first-project/first.md
uv run trefoil --project first-project run
uv run trefoil --project first-project status
```

### Linux shell

```sh
uv sync --locked
mkdir first-project
cat > first-project/trefoil.toml <<'EOF'
[lanes.demo]
adapter = "fake"
EOF
cat > first-project/first.md <<'EOF'
---
goal: Verify the first card exists
lane: demo
resource_class: light
done_when:
  - file_exists: first.md
---
EOF
uv run trefoil --project first-project doctor
uv run trefoil --project first-project submit first-project/first.md
uv run trefoil --project first-project run
uv run trefoil --project first-project status
```

Look for `Finished: 1 done` and `all 1 checks passed`. Submission reads the card from the invoking directory. Evidence paths resolve inside the project. A held queue with no job started exits 3. Check `status` for the reason or use `run --watch` to wait. State, logs and prompts stay under `.trefoil/`, which creates its own ignore file. Keep that directory local. Use UTF-8 for cards and UTF-8 without a BOM for TOML.

## Run your own tasks

Install and sign in to the vendor CLI separately. Check `doctor`, then replace the demo lane and use a goal and evidence checks appropriate to the project. Review commands and cards before running them. Gate commands execute locally with your permissions. Headless Claude may need a permission mode. Choose one appropriate to the work. This example requests planning only.

```toml
[lanes.claude]
permission_mode = "plan"
requires_approval = true
max_parallel = 1

[lanes.codex]
sandbox = "workspace-write"
cooldown_minutes = 15
```

Use `approve ID` to release an approval hold, `cancel ID` to cancel work and `retry ID` to requeue a failed, cancelled or needs-work job. Higher integer `priority` runs first within eligible work. Lane `enabled = false` disables dispatch. A command override supplies the executable and base arguments. Set model, sandbox and permission mode on the lane, max_turns on the card and other arguments in the lane's extra_args array.

A quota window's `budget_minutes` is your own time throttle. It cannot tell you your remaining subscription balance. Exhaustion messages can hold a lane until reset or cooldown. CPU and RAM thresholds cover all jobs. GPU checks cover gpu-heavy jobs and classes with a positive VRAM estimate. The default gpu-heavy reservation is 1024 MiB. Tune it for your workload. For Linux, AMD GPUs and macOS, see [hardware backends](docs/HARDWARE.md).

[Design and configuration](docs/DESIGN.md) · [Requirements](docs/REQUIREMENTS.md) · [MIT license](LICENSE)

## Govern an existing pueue queue

Governor mode lets Trefoil decide when the tasks of a running [pueue](https://github.com/Nukesor/pueue) queue may start, without owning their processes. It reads `pueue status --json` and releases a task with `pueue enqueue` or `pueue start`. It never pauses, kills or restarts a task. Map the queue groups you want governed to lanes, then start in shadow mode, which logs every decision and releases nothing. `uv run trefoil --project DIR init --governor` writes a starter file from your queue groups, your hardware and the agent CLIs it finds; [the governor quickstart](docs/QUICKSTART-governor.md) walks through it. By hand, the core of the file is:

```toml
[lanes.codex]
max_parallel = 2              # the lane cap; run mode sets the group's parallel to it

[governor.groups]
agents = "codex"              # pueue group -> lane

[hardware.thresholds]
ram_free_mb_min = 8192        # absolute limits: no new start below 8 GB free RAM
cpu_percent = 0
cpu_avg_percent_max = 85      # averaged over several readings
```

```sh
uv run trefoil gov shadow --once          # what would be released, held or skipped, and why
uv run trefoil gov explain 12             # one task: profile, effort, guards, decision
uv run trefoil gov status                 # the last decision per task
uv run trefoil gov status --html status.html   # the same as one page for a phone, with a hardware trend
uv run trefoil gov run --interval 30      # release for real, one tick every 30 s
uv run trefoil report                     # finished, held, failed, idle lanes and quota left
```

The task folder comes from the command line (`--task-dir DIR` by default). Its brief (`TASK.md`), `EFFORT.txt` and `RESOURCES.txt` say what the task needs. New work should be added stashed (`pueue add --stashed`), so the queue cannot start more than the governor admitted. A task without `EFFORT.txt` gets a tier from the planner, with its reasons; run mode writes it to `EFFORT.txt` before the release. The built-in guards apply to governed tasks too: a brief without a time box, for example, is skipped until it has one. Read [the governor design](docs/GOVERNOR.md) and the [commented example configuration](docs/examples/governor.toml) before the first `gov run`.

## Check a rules folder

Use this in trefoil.toml to replace the default file list.

```toml
[hygiene]
files = ["AGENTS.md", "rules/**/*.md"]
check_guards = true
```

Run `uv run trefoil --project first-project hygiene check` for a report and proposed diff. With check_guards enabled, missing local references in guard or hook instructions receive an unenforced-rule warning. This checks existence only. It cannot establish whether an installed hook actually runs.

## See how each lane plays a game

The arena is five small games: a card duel, a three-way pet skirmish, a rule-keeping tower, a maze raid and a paper stock market (alone, and three accounts on one market with a banker's seat). Each lane reads the rules and writes one small Python bot under a size cap; the bots then play on fixed seeds, with no model calls, and a report shows score, mistakes, habits and whether each lane's stated plan matches what its bot does. There is no winner: the page opens with where each lane fits (command, execution, or reports kept out of review). The market is paper trading only: no broker, no real money, and no market data in this repository. Commands that call a model ask first.

```
uv run trefoil --project first-project arena games
uv run trefoil --project first-project arena write --game duel --lane claude
uv run trefoil --project first-project arena play --game duel
uv run trefoil --project first-project arena report --game duel
```

It measures reasoning and code written from a specification, not long coding tasks. Read [the arena guide](docs/ARENA.md) first: it covers the by-hand route for tools without a headless CLI, the revision rounds and the limits of the bot sandbox.

## Compact the tools' session histories every day

Claude Code, Codex and Antigravity keep every session on disk. `trefoil sessions` packs the sessions that have gone quiet into one compressed archive, each copy checked byte for byte. By default the tools' own files are not touched; `mode = "move"` in `[sessions]` also frees their space, and `trefoil sessions restore` puts any of them back.

```
uv run trefoil --project first-project sessions plan       # what would happen; changes nothing
uv run trefoil --project first-project sessions compact
uv run trefoil --project first-project sessions schedule   # prints the daily line for this computer
```

Read [the guide](docs/SESSIONS.md) for where each tool keeps its history, what happens to the originals in each mode, and how to restore.
