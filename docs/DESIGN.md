# Trefoil v1 design

This document describes how v1 is built. What to build is in `REQUIREMENTS.md`; why each notable choice was made is in `DECISIONS.md` (referenced here as D1, D2, ...).

## 1. Shape of the system

Trefoil is one Python package (`src/trefoil`) with one console entry point (`trefoil`). Everything runs locally. There is no daemon: `trefoil run` is a foreground worker that drains a durable queue, and every other command is a short-lived process that reads or writes the same state.

```
            task card (.md)                     trefoil.toml
                  |                                  |
           trefoil submit                         Config
                  v                                  |
   +--------------------------+                      |
   |  SQLite state (.trefoil) | <--------------------+
   |  jobs / outcomes / tools |
   |  canary history          |
   +--------------------------+
                  ^
                  |  claim (one transaction)
           trefoil run (worker)
                  |
   Scheduler.decide(job, snapshot) --- HardwareBackend.read()
                  |                --- quota window state
                  v
        AgentAdapter.run(prompt)   -> official vendor CLI (subprocess)
                  v
        Gate.evaluate(done_when)   -> evidence, outside the agent
                  v
   job state: done | needs-work | failed
   + outcome record + handoff packet (+ submit handoff_to card)
```

Trefoil stores project state under .trefoil/. Opening the database creates .trefoil/.gitignore containing * unless one already exists. Diff checks also exclude this directory.

| Path | Content |
| --- | --- |
| `.trefoil/state.sqlite` | queue, outcomes, tool registry, canary history |
| `.trefoil/jobs/<job-id>/` | `prompt.md`, `stdout.txt`, `stderr.txt`, `evidence.json`, `handoff.md` |
| `.trefoil/tools/` | crystallized tool definitions and replay cases (M3) |
| `.trefoil/hygiene/` | last hygiene report and proposed diff (M2) |
| `.trefoil/governor.jsonl` | governor decisions, parallel changes, errors and finished-task outcomes (v1.1) |
| `.trefoil/governor_seen.json`, `governor_seen.shadow.json` | finished external tasks whose outcome run (shadow) mode already handled |
| `.trefoil/governor_resumed.json` | `paused_by_governor` tasks already resumed once; never resumed again |
| `.trefoil/routing.jsonl` | routing outcomes per lane and category: passed, failed, declined, punted, limit |
| `.trefoil/proposals/` | draft guards from repeated unknown failures; `accepted/` keeps accepted ones |
| `.trefoil/power.json`, `power.jsonl` | full power state and its start, stop and end log |
| `.trefoil/reports/` | owner reports (Markdown and JSON); `report_state.json` holds the last report time |

The project root is the directory given by `--project`, else `TREFOIL_PROJECT`, else the nearest parent of the current directory that holds `trefoil.toml`, else the current directory.

## 2. Module map

| Module | Milestone | Responsibility |
| --- | --- | --- |
| `trefoil.cli` | M1+ | `argparse` front end. Thin: parses arguments, calls the modules below, prints. |
| `trefoil.config` | M1 | Loads `trefoil.toml` into frozen dataclasses with defaults; validates. |
| `trefoil.cards` | M1 | Parses and validates task cards (YAML front matter + Markdown body). |
| `trefoil.store` | M1 | SQLite connection, schema, schema version. The only module that knows table layouts' DDL. |
| `trefoil.jobqueue` | M1 | Durable queue operations: submit, claim, heartbeat, finish, recover, list. |
| `trefoil.scheduler` | M1 | Admission control. A pure function from (job, snapshot) to (admit?, reasons). |
| `trefoil.quota` | M1 | Quota-window arithmetic and usage accounting per lane. |
| `trefoil.hardware` | M1 | `HardwareBackend` interface; `system` (psutil, `/proc` fallback on Linux), `nvml` (nvidia-ml-py), `nvsmi`, `rocmsmi`, `select` (probe choice), `fake`. See [HARDWARE.md](HARDWARE.md). |
| `trefoil.adapters` | M1 | `AgentAdapter` interface; CLI adapters for Claude Code, Codex CLI, Gemini CLI; `fake`. |
| `trefoil.gate` | M1 | Acceptance gate: runs `done_when` checks and returns evidence. |
| `trefoil.gatebaseline` | v1.1 | The known-failure baseline of the `test_report` check: reads the TOML file, sorts a report's cases against it, renders a starter file. |
| `trefoil.cli_gate` | v1.1 | The `gate baseline` command. |
| `trefoil.runner` | M1 | Worker loop: claim, build prompt, run adapter, run gate, record outcome. |
| `trefoil.outcomes` | M1 | Outcome records per lane, role and task type. |
| `trefoil.doctor` | M1 | Environment report: hardware readings, agent CLIs found, config and state health. |
| `trefoil.handoff` | M2 | Handoff packet model, writer and reader. |
| `trefoil.projectmap` | M2 | Project map model, builder, slices, staleness check. |
| `trefoil.hygiene` | M2 | Lints instruction files, skills and workflows; proposes a cleaned version as a diff. |
| `trefoil.crystallizer` | M3 | Package: `redact`, `transcripts` (readers), `mining` (shapes, sequences, proposals), `classify`, `tools` (run and replay), `registry` (states, usage, review, savings), `settings`. |
| `trefoil.mcp_server` | M3 | One MCP server (official SDK, stdio) that serves enabled tools. |
| `trefoil.cli_tools` | M3 | The `crystallize`, `tools` and `mcp` commands, kept out of `cli.py` to keep it readable. |
| `trefoil.canary` | M4 | Package: `tasks` (three tasks, each a prompt, an answer schema and a seeded simulator), `stats` (bootstrap intervals, the regression rule), `analyzer` (scoring, per-model history, report). |
| `trefoil.cli_canary` | M4 | The `canary` commands. |
| `trefoil.executors` | v1.1 | Pueue client: status parsing, a task's log, and release commands only (`enqueue`, `start`, `stash`, `parallel`, `add --stashed`). No pause, kill or remove. |
| `trefoil.locks` | v1.1 | Reads lock files in three formats (`pid\|owner\|iso`, `owner HH:MM`, a directory with an owner file). Never writes or removes one. |
| `trefoil.resources` | v1.1 | Declared demands (slots, locks, RAM, VRAM, GPU), capacities and `fits`/`check` against running and warming tasks. |
| `trefoil.governor` | v1.1 | Task profiles, the decision tick, finished-task outcomes, lane holds and the decision log. |
| `trefoil.wiring` | v1.1 | Connects guards, effort/planner/power, failures and routing to the governor (`build_governor`), and composes the owner's report. |
| `trefoil.effort` | v1.1 | Effort tiers with reasons, owner caps (dated or not), streak check, tier-to-model per lane, fallback check. |
| `trefoil.planner` | v1.1 | Tier and queue order per job from quota left and full power; "use it" suggestions before a reset. |
| `trefoil.power` | v1.1 | Full power: typed confirmation, logged, ends by itself; never lifts an owner cap. |
| `trefoil.guards` | v1.1 | Built-in and declarative guards, each with pass and fail examples; proposals and acceptance. |
| `trefoil.failures` | v1.1 | Failure classes and handling, decline and punt detection, guard proposals from repeated unknown failures. |
| `trefoil.seats` | v1.1 | Seat-to-lane map, brief templates, `render`, the hard-limits block and the authorization line. |
| `trefoil.brieflint` | v1.1 | Brief lint (rules in `seats/LINT.md`). |
| `trefoil.preflight` | v1.1 | The executor's `PREFLIGHT.md` and its gate. |
| `trefoil.routing` | v1.1 | Outcome log, `next_lane`, `route`; hard limits block a card in every lane. |
| `trefoil.report` | v1.1 | The owner's report, the idle-lane watchdog and report delivery. |
| `trefoil.methods` | v1.1 | Production method choice for 3D assets and video from hardware ceilings. |
| `trefoil.skills` | v1.1 | Skill lookup by name or by overlap with a brief; only front matter is read. |
| `trefoil.quick` | v1.1 | A ready task folder from a short brief and an area template. |
| `trefoil.cli_gov` | v1.1 | The `gov`, `quick`, `guards`, `lint`, `report`, `power`, `route`, `method` and `skills` commands. |
| `trefoil.onboarding`, `trefoil.cli_init` | v1.1 | `trefoil init --governor`: a starter `trefoil.toml` from `pueue status --json` groups, one hardware reading and the agent CLIs on PATH. Pure functions plus a thin command; reads the queue only. |

Dependency direction: `cli` -> feature modules -> (`store`, `config`). `scheduler`, `quota`, `gate`, `cards` and the crystallizer's mining code do no I/O against the state database, which keeps them unit-testable with plain values.

## 3. Task cards (`trefoil.cards`)

A card is a Markdown file that starts with YAML front matter:

```markdown
---
goal: Add a retry to the upload client
lane: codex                 # or {name: codex, role: implementer}
role: implementer           # optional; defaults to the lane's configured role
task_type: bugfix           # optional; default "general" (see D9)
resource_class: light       # gpu-heavy | browser | cpu-heavy | light
quota:
  max_minutes: 20           # hard wall-clock cap, also the scheduler's size estimate
  max_turns: 30             # passed to adapters that support it
  window_policy: normal     # normal | backfill | ignore
context: [architecture, module:upload]   # project-map slice ids
done_when:
  - command: "uv run pytest tests/test_upload.py -q"
  - file_exists: docs/upload.md
  - file_matches: {path: CHANGELOG.md, contains: "retry"}
  - test_report: {path: build/junit.xml, min_passed: 3}
  - screenshot: shots/upload.png
  - diff_paths: {allowed: ["src/upload/**", "tests/**", "docs/**"]}
handoff_to: cards/review-upload.md
---
Free-form Markdown: details the agent needs.
```

`parse_card(text, source) -> TaskCard` returns a frozen dataclass or raises `CardError` listing every problem found. Validation: `goal`, `lane`, `resource_class` and a non-empty `done_when` are required (D8); unknown keys are errors so typos do not silently drop a check. The parsed card is stored in the queue at submit time; the gate later runs the stored copy, so an agent cannot weaken its own checks by editing the card file.

Optional fields for governor mode (`GOVERNOR.md`). They are validated here; the modules named in `GOVERNOR.md` give them meaning.

```yaml
effort: high                 # low | medium | high | xhigh | max | ultra | persistent
skills: [asset-review]       # skill names the brief should load
resources: [slot:engine, lock:engine, ram_mb:4000, vram_mb:6000]   # also {lock: engine}
seat: executor               # commander | executor | writer
owner_authorization: "The system under test is the user's own."
category: tooling            # routing category
time_box_minutes: 45         # positive whole number
rounds: 3                    # positive whole number
```

A resource is `kind:value`: `slot:NAME` and `lock:NAME` name a capacity, `ram_mb:N` and `vram_mb:N` are positive amounts in MB. Entries are normalized (`"ram_mb: 4000"` becomes `ram_mb:4000`), and a name or an amount kind may appear once. `cards.parse_resource(entry)` is the shared parser.

## 4. Configuration (`trefoil.config`)

`trefoil.toml` at the project root. Everything has a default, so an empty or missing file is valid.

```toml
[limits]                      # concurrency per resource class
gpu-heavy = 1
browser = 1
cpu-heavy = 1
light = 4

[hardware]
gpu_probe = "nvml"            # nvml | nvidia-smi | rocm-smi | none | auto
cpu_samples = 3               # readings averaged for cpu_avg_percent_max
disk_path = ""                # where free disk space is read; empty = the project root

[hardware.thresholds]         # admission stops past these; 0 = not checked
gpu_vram_percent = 90
gpu_temperature_c = 85
gpu_power_w = 0
cpu_percent = 90
ram_percent = 90
ram_free_mb_min = 0           # absolute limits (D34), all off by default
gpu_vram_used_mb_max = 0      # GPU-wanting jobs only
cpu_avg_percent_max = 0
disk_free_mb_min = 0

[hardware.estimates.gpu-heavy]   # what starting one job of this class is assumed to add (D5)
gpu_vram_mb = 8000
ram_mb = 4000

[lanes.claude]
adapter = "claude"            # claude | codex | gemini | fake
role = "design-review"
model = ""                    # optional, recorded with outcomes
command = []                  # optional executable and base arguments

[lanes.claude.quota]
window_minutes = 300
anchor = "2026-01-05T00:00:00+08:00"   # any known reset instant; windows repeat from it
budget_minutes = 120          # agent wall-clock minutes Trefoil may spend per window (D6)
default_job_minutes = 15      # estimate for cards without quota.max_minutes
backfill_minutes = 30         # tail of the window in which backfill jobs may use leftovers
```

Built-in lanes `claude`, `codex` and `gemini` exist without configuration (adapter of the same name, no quota window, role `unassigned`).

**Absolute hardware limits (D34).** The percent thresholds compare shares of a total; the absolute ones compare amounts, for a workstation where a share says little (a 16 GB card that idles at 91 % VRAM). Each is off at 0, and both kinds can be set together.

| Threshold | Holds | Compared with |
| --- | --- | --- |
| `ram_free_mb_min` | every job | free RAM (total minus used) |
| `gpu_vram_used_mb_max` | jobs that want a GPU (`gpu-heavy`, or a positive VRAM estimate) | used VRAM on each GPU |
| `cpu_avg_percent_max` | every job | CPU averaged over the last `cpu_samples` readings |
| `disk_free_mb_min` | every job | free space at `disk_path` |

`[hardware] gpu_probe` picks how GPUs are read: NVML (default), the driver's `nvidia-smi` command, AMD's `rocm-smi`, `none` to skip GPU checks with a note, or `auto` to choose one when the configuration loads ([HARDWARE.md](HARDWARE.md)).

Top-level tables owned by other modules are accepted here and read by their module with `load_extension_table(root, name)`: `hygiene`, `map`, `crystallizer`, `canary`, and for governor mode `governor`, `resources`, `effort`, `guards`, `seats`, `policy`, `routing`, `report`, `methods`, `skills`, `quick`. `docs/examples/governor.toml` shows every governor-mode key with a comment.

## 5. State and queue (`trefoil.store`, `trefoil.jobqueue`)

A built-in SQLite queue (D1). One table drives scheduling:

```
jobs(
  id TEXT PRIMARY KEY,          -- short random id
  seq INTEGER UNIQUE,           -- submit order for priority ties
  card_path TEXT, card_json TEXT,   -- snapshot of the parsed card
  lane, role, task_type, resource_class,
  state TEXT,                   -- awaiting-approval | queued | running | done | needs-work | failed | cancelled
  hold_reason TEXT,             -- why a queued job was not admitted last time it was considered
  attempts INTEGER,
  submitted_at, started_at, finished_at,      -- UTC ISO-8601
  worker_pid, worker_started,   -- identity of the `trefoil run` process that claimed it
  child_pid, child_started,     -- identity of the agent process Trefoil spawned
  heartbeat_at,
  start_commit TEXT,            -- git HEAD when the job started (for diff checks)
  handoff_from TEXT,            -- job whose packet this job receives
  result_json, evidence_json
)
outcomes(job_id, attempt, lane, role, task_type, model, state, passed, started_at, finished_at, duration_s, quota_minutes, tokens_used)
approvals(job_id, approved_at)
lane_holds(lane, until_at)
meta(key, value)
```

Key operations, each one transaction (`BEGIN IMMEDIATE`, WAL mode), so several `trefoil run` processes are safe together:

- `submit(card) -> job_id`
- `claim_next(decide) -> Job | None`: walks eligible jobs by descending integer priority, then submission order, asks the scheduler about each against a snapshot that is updated as jobs are admitted, marks the first admissible one `running`, and stores a fresh `hold_reason` on each job it skipped. A held job does not block admissible jobs behind it.
- `heartbeat(job_id)`, `finish(job_id, state, result, evidence)`
- `recover()`: handles jobs left `running` by a worker that no longer exists (process identity = pid + start time, via psutil). If the agent process Trefoil started is still alive, the job stays `running` and keeps its concurrency slot (reported as orphaned in `status`). After an orphan exits, the worker checks its evidence before retrying. Passing evidence completes the job. Failed evidence at the attempt limit leaves it in needs-work. Recovery never signals any process.

**Hands off other processes.** The only processes Trefoil ever terminates are children it spawned itself in the current worker (timeouts and Ctrl-C), found through the `Popen` handle and that child's own descendants.

## 6. Scheduler (`trefoil.scheduler`, `trefoil.quota`, `trefoil.hardware`)

```python
@dataclass(frozen=True)
class Snapshot:
    now: datetime
    running: Mapping[str, int]              # resource class -> running jobs
    hardware: HardwareReading
    quota: Mapping[str, QuotaState]         # lane -> window state
    normal_waiting: Mapping[str, bool]      # lane -> a normal-policy job is queued

def decide(job: JobView, snapshot: Snapshot, config: Config) -> Admission:
    """Admission(admit: bool, reasons: tuple[str, ...]). Pure; no I/O."""
```

Before `decide`, the runner asks `cap_reasons(job, running, config, now, finished_runs) -> tuple[str, ...]` for the owner's hard caps, in order: a disabled lane, the lane's `max_parallel`, its account's `max_parallel` and the account's weighted budget. It is pure (running jobs are `JobView`s with `started_at`; `finished_runs(lane, since)` yields finished run times), lists every binding cap, and nothing on a card can raise these caps. The runner holds the job with the first one.

Checks, in order; every failed check contributes a human-readable reason shown by `trefoil status`:

1. **Concurrency.** `running[class] < limits[class]`.
2. **Hardware guard.** CPU, RAM and disk thresholds apply to all jobs. GPU thresholds apply to gpu-heavy or positive-VRAM estimates. A reading already past a limit holds new jobs ("free RAM 3200 MB is below the 8192 MB minimum; not admitting new jobs"). Otherwise the job's class estimate, plus the estimates of jobs that started moments ago, is added to the current reading; if the sum crosses a percent or absolute limit the job is held ("would push VRAM to 97% > 90%", "would leave 6000 MB of free RAM (minimum 8192 MB)"). Missing GPU readings skip GPU checks and say so (D5); a missing disk reading skips the disk check and says so.
3. **Quota window.** For lanes with a window: `used + estimate <= budget` for `normal` jobs; `backfill` jobs need the window to be inside its last `backfill_minutes`, leftover budget for their estimate, and no admissible normal job waiting on that lane; `ignore` skips the individual lane window only. `used` is Trefoil's own recorded run time on that lane within the window, or the vendor CLI's own usage figure when an adapter can read one (D6).

Hardware interface (the small backend seam asked for by the requirements):

```python
@dataclass(frozen=True)
class GpuReading: index: int; name: str; vram_used_mb: float; vram_total_mb: float; temperature_c: float | None; power_w: float | None; utilization_percent: float | None
    # properties: vram_percent, vram_free_mb
@dataclass(frozen=True)
class HardwareReading: cpu_percent: float; ram_used_mb: float; ram_total_mb: float; gpus: tuple[GpuReading, ...]; gpu_note: str  # why gpus is empty, if it is
    disk_free_mb: float | None; cpu_avg_percent: float | None   # properties: ram_percent, ram_free_mb

class GpuProbe(Protocol):
    def read(self) -> tuple[tuple[GpuReading, ...], str]: ...   # (gpus, note)

class HardwareBackend(Protocol):
    name: str
    def read(self) -> HardwareReading: ...
```

`SystemBackend` composes psutil (CPU, RAM, free disk at `disk_path`) with a GPU probe; `SystemBackend.from_config(config)` follows `[hardware]`. Probes: `NvmlProbe` (nvidia-ml-py; imported lazily), `NvidiaSmiProbe(run=subprocess.run, exe="nvidia-smi")` (one `--query-gpu=index,name,memory.used,memory.total,temperature.gpu,power.draw,utilization.gpu --format=csv,noheader,nounits` call with a timeout and no console window; `[N/A]` readings become `None`) `RocmSmiProbe` (one `rocm-smi ... --json` call, parsed by meaning because field names differ between ROCm releases) and `NoGpuProbe`. For every probe a failure becomes an empty GPU list plus a note. `CpuAverager(window)` keeps the last `window` CPU samples: each read takes one non-blocking psutil sample, which covers the time since the previous one; the first sample in a thread blocks briefly because psutil's first non-blocking value means nothing. `FakeBackend` returns scripted readings for tests. A new OS or GPU vendor is a new class implementing `read()`. psutil is imported on first use; on Linux, RAM and CPU fall back to `/proc/meminfo` and `/proc/stat` when it cannot be imported or read.

## 7. Adapters (`trefoil.adapters`)

```python
@dataclass(frozen=True)
class RunRequest: prompt: str; cwd: Path; timeout_s: float | None; max_turns: int | None; model: str; job_dir: Path
@dataclass(frozen=True)
class RunResult: exit_code: int | None; timed_out: bool; final_text: str; duration_s: float; error: str

class AgentAdapter(Protocol):
    name: str
    def find(self) -> str | None: ...            # path of the official CLI, or None
    def run(self, request: RunRequest, on_spawn: Callable[[int], None]) -> RunResult: ...
    def read_usage(self) -> float | None: ...    # fraction of the quota window used, if the CLI exposes it
```

`CliAdapter` is the shared implementation: resolve the executable with `shutil.which`, spawn it with the prompt on stdin (D7), stream stdout/stderr to the job directory, enforce the timeout by terminating its own child tree. The three vendor adapters are small declarations (default argv, how to pass `max_turns`/`model`, how to extract the final text). Only the official CLIs are invoked; no tokens are read, no HTTP is spoken. `FakeAdapter` runs a Python callable, for tests and for dry runs.

## 8. Acceptance gate (`trefoil.gate`)

```python
def evaluate(checks: Sequence[Check], ctx: GateContext) -> GateResult
# GateResult(passed: bool, results: tuple[CheckResult, ...])
# CheckResult(kind, spec, passed, detail)   -> stored as evidence.json
```

| Check | Passes when |
| --- | --- |
| `command` | the command exits 0 (string: via the shell; list: argv) |
| `file_exists` | the path exists and is a non-empty file |
| `file_matches` | the file exists and matches `pattern` (regex), `contains`, or `sha256` |
| `test_report` | the JUnit XML report parses, has at least one test case, `failures + errors == 0` and at least `min_passed` (default 1) passed tests. With `baseline`, failures listed in the baseline file do not count (see below) |
| `screenshot` | the file exists, is non-empty and starts with a known image signature |
| `diff_paths` | every path changed since `base` (default: the commit at job start) matches an `allowed` glob |

#### Known-failure baseline for `test_report` (D47)

When tests have been red for days for a reason outside the task, every report says "3 failed" and a fourth, new failure does not stand out. A baseline file lists the known ones, so the check fails only on what is new:

```yaml
done_when:
  - test_report: {path: build/junit.xml, baseline: qa/known-failures.toml, stale_days: 14}
```

```toml
# qa/known-failures.toml
[[known]]
id = "tests.test_levels::test_level_07_loads"     # classname::name of the test case
reason = "fixture data is broken; owner: content team"
added = 2026-01-05
```

- **Fails on:** a failure whose id is not listed; any test case with an `<error>` (a crash) or a failure whose type or message says it timed out, listed or not; fewer than `min_passed` passed tests; a report that is missing, unreadable or has no test cases; a baseline file that is missing, is not valid TOML, or has an entry without an id, a reason or an `added` date (or with a date in the future, an unknown key or a duplicate id). A baseline that cannot be used covers nothing.
- **Lists, without failing:** known failures that still fail, with their count; entries whose test now passes (`fixed, remove from baseline`); entries whose test was skipped or is not in the report (`in the baseline but not run`); entries added more than `stale_days` ago (default 14: `stale, owner needed`).
- **Starter file:** `trefoil gate baseline --from build/junit.xml [--out FILE] [--reason TEXT]` prints (or writes) a baseline of the report's plain failures, dated today. It leaves out errors and timeouts and says how many. Without `--reason` every reason is empty, and the gate refuses the file until each one is written. `--out` never overwrites an existing file.

Paths are read from the project root, like `path`. A check without `baseline` behaves as before.

Missing evidence is a failed check, never a skipped one. The runner marks a job `done` only if the adapter run completed and every check passed; otherwise `needs-work` with the failing `CheckResult`s attached. A crashed or timed-out agent run is `failed`.

## 9. CLI

| Command | Milestone | Purpose |
| --- | --- | --- |
| `trefoil submit CARD...` | M1 | validate cards and queue them |
| `trefoil approve ID` / `cancel ID` / `retry ID` | M1 | release approval, request cancellation or submit another attempt |
| `trefoil status [--json]` | M1 | queue view: state, hold reasons, limits, orphaned jobs |
| `trefoil run [--watch] [--max-jobs N]` | M1 | worker: drain the queue under admission control |
| `trefoil doctor [--json]` | M1 | GPU/CPU/RAM readings, agent CLIs found, config and state checks |
| `trefoil handoff show JOB` / `check FILE` | M2 | print or validate a handoff packet |
| `trefoil map build` / `status` / `slice ID...` / `verify ID...` | M2 | project map |
| `trefoil hygiene check` / `apply` | M2 | lint instruction files; apply the proposed diff only on request |
| `trefoil gate baseline --from JUNIT_XML [--out FILE] [--reason TEXT]` | v1.1 | write a starter known-failure baseline for the `test_report` check (section 8) |
| `trefoil crystallize mine [PATH...]` / `replay [NAME]` / `savings` | M3 | mining, replay tests, token-savings report |
| `trefoil tools list` / `show` / `approve` / `disable` / `retire` / `review` | M3 | registry and approval flow |
| `trefoil mcp serve [--domain D]` / `config` | M3 | the shared MCP server (stdio), and the entry to add to a CLI's MCP settings |
| `trefoil canary list` / `show TASK` / `run --lane L` / `score FILE` / `report` / `history` | M4 | canary analyzer |
| `trefoil gov shadow` / `run` / `status` / `explain TASK_ID` | v1.1 | govern an external queue (`GOVERNOR.md` section 8) |
| `trefoil init --governor [--map GROUP=LANE] [--pueue EXE] [--output FILE]` | v1.1 | write a starter governor configuration (`QUICKSTART-governor.md`) |
| `trefoil quick BRIEF --area A --lane L --dir D` | v1.1 | a task folder from a short brief |
| `trefoil guards list` / `test` / `proposals` / `accept NAME` | v1.1 | guards and their examples |
| `trefoil lint BRIEF_FILE` | v1.1 | brief lint |
| `trefoil report` | v1.1 | the owner's report |
| `trefoil power full --until T` / `off` / `status` | v1.1 | full power, confirmed at an interactive terminal with a one-time code |
| `trefoil route explain CATEGORY` / `method suggest KIND` / `skills suggest BRIEF` | v1.1 | routing, method and skill advice |

Exit 0 indicates success. Exit 1 indicates failed work or a finding. Exit 2 indicates invalid input. The worker exits 3 when work remains held and it started no jobs.

## 10. Handoffs and project map (M2)

**Handoff packet** (`.trefoil/jobs/<id>/handoff.md`): YAML front matter (`trefoil_handoff: 1`, job, goal, card, lane, role, state, created, commit) and exactly four sections in fixed order: `## Done`, `## Evidence`, `## Not done`, `## Pitfalls`. *Evidence* is written by Trefoil from the gate results. The other three come from the agent's report block (a delimited block at the end of its output, requested by the prompt) and are labelled as the agent's claim. `read_packet()` rejects files with missing, duplicated or reordered sections. When a job finishes `done` and its card has `handoff_to`, that card is submitted with `handoff_from` set; its prompt contains the packet and the requested project-map slices, and nothing from the previous agent's transcript.

**Project map** (`docs/PROJECT_MAP.md` by default): Markdown sections in four layers (architecture, modules, decisions, state). Each section starts with a marker comment carrying its id, layer, watched paths, and `verified=<date> commit=<sha>`. `map build` creates missing sections from a deterministic repository scan and leaves existing section bodies untouched; `map verify` restamps sections the user has checked; `map status` lists sections whose watched paths changed since their commit; `map slice` prints selected sections for a prompt. The map links to `AGENTS.md` for rules instead of copying them.

## 11. Hygiene check (M2)

Inputs: instruction files (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`), skills and workflows. The list is `[hygiene] files` in `trefoil.toml`; the default also covers `.claude/skills/**/*.md`, `.claude/commands/**/*.md`, `.agents/skills/**/*.md`, `.agent/workflows/**/*.md`, `skills/**/*.md` and `workflows/**/*.md`. Findings: `duplicate` (same normalized rule text within or across files), `contradiction` (same normalized subject under opposite polarity, e.g. always/never), `dead-reference` (back-ticked path or command that does not resolve), `oversized` (over configured lines/bytes), `no-reason` (imperative rule without a stated reason). Output: a report plus one unified diff with the mechanical fixes (duplicate removal). `hygiene apply` applies that diff only when the user runs it and confirms; nothing is rewritten otherwise.

## 12. Crystallizer and MCP server (M3)

Pipeline: `redact -> read transcripts -> shape commands -> mine sequences -> propose tools -> classify -> replay -> registry -> MCP server`.

- **Redaction** (`redact.py`) runs on each raw line before it is parsed, so nothing downstream ever holds a secret. Replacements keep a JSON line valid.
- **Readers** (`transcripts.py`) turn Claude Code project logs and Codex rollout logs into a common `Session(vendor, session_id, model, actions)`. An `Action` is one shell command the assistant ran plus its recorded result. Only structured shell calls are read as actions; message text and tool output are data and are kept only as the recorded result of a command. A Gemini reader is not part of v1.
- **Shapes** (`mining.shape_of`): the program, its subcommand words and its flags are literal; every other token is a slot. A pipeline counts as a single step. Simple double-ampersand chains expand into successive steps. Unsupported commands (redirects, expansions, globs), failed commands and commands holding a redaction marker have no shape and end a sequence.
- **Mining** (`mining.mine`): runs of 2 to 6 consecutive shaped commands whose shapes repeat at least 3 times in at least 2 sessions (all configurable). Longest first, and an action is used by at most one proposal. Slots whose value never changes become literals, unless the value is free text; slots that vary become inputs, and slots that always vary together share one input.
- **Proposal**: a name built from program and subcommand words, a JSON input schema (string inputs, no extras), a description generated from structure only, steps as argv templates, up to 5 replay cases (recorded inputs, commands and results), and evidence (occurrences, sessions, vendors, models, token estimates).
- **Classification** (`classify.py`): an allowlist; `read-only` only when every step is a known read-only form, otherwise `write` with a reason per step.
- **Running a tool** (`tools.py`): validate inputs against the schema, render each step to an argv list, run the steps in order without a shell in the project root, stop at the first failure. The executor is injected: `SubprocessExecutor` for real runs, `RecordingExecutor` for replay.
- **Replay test** (`tools.replay`): the tool is run with each recorded input against the recording; it passes when it issues exactly the recorded commands and gets the recorded results. Nothing is executed.
- **Registry** (`registry.py`, table `tools`, files in `.trefoil/tools/<domain>/<name>.json`): states `proposed`, `enabled`, `disabled`, `retired`. A tool is identified by a signature of its steps, so mining again updates evidence instead of adding a copy and never changes a state the user chose. Read-only tools with a passing replay are enabled when proposed (`auto_enable_read_only`); write tools wait for `trefoil tools approve`, which prints the steps and asks. `review` flags tools that are unused, contained in another tool, or absent from the newest model's sessions; it changes nothing.
- **MCP server** (`mcp_server.py`): one stdio server on the official SDK's low-level `Server`. It lists the `mcp_max_tools` most used enabled tools; when more exist it adds `trefoil_find_tool` and `trefoil_call_tool`, so rarely used tools cost no context until asked for. Every call re-reads the tool's state, validates arguments, runs the steps and counts the use. `--domain` serves one domain only.
- **Savings report**: per tool and total: estimated tokens of the separate shell calls versus one tool call, multiplied by actual uses (and, separately, by how often the sequence was seen in the mined transcripts).

## 13. Canary analyzer (M4)

A canary task (`canary/tasks.py`) is a prompt, a short JSON answer (a few bounded numbers) and a seeded simulator that turns the answer into a score in [0, 1]. Scoring costs no tokens and is repeatable: the same answer and seed always give the same score. Answers are data interpreted by the simulator; nothing a model writes is executed.

| Task | The answer sets | The simulator plays |
| --- | --- | --- |
| `adaptive-opponent` | base effort, gain, key-round effort, window | 30 players of different skill x 100 card matches; scores the share kept at a 40-60% win rate times how seriously key rounds were played |
| `pity-curve` | base rate, soft pity start, ramp, hard pity | pulls until 4000 rare drops; scores pace, early luck and absence of droughts |
| `rating-schedule` | initial K, final K, games to settle | 3000 rated matches among 60 players; scores prediction error between a coin flip and an oracle |

- **Samples.** `canary run --lane L` asks a lane for N answers per task (each in a fresh temporary Git repository outside the project), `canary score FILE` takes recorded answers. A reply that holds no usable answer is a valid sample with score 0; an agent run that fails (CLI missing, quota, timeout) records nothing, because it says nothing about the model.
- **History** (tables `canary_runs`, `canary_samples`): every run keeps task, model identifier, settings, seed, source (`lane` or `recorded`) and each sample's answer and score.
- **Report** (`analyzer.History.report`): per model and task, the latest run's mean with a seeded percentile-bootstrap confidence interval, next to the pooled interval of eligible earlier runs of the same model and seed.
- **Regression rule** (`stats.compare`): `regression` only when both sides have at least `min_samples` samples and the latest adjusted interval lies at least 0.03 below the baseline interval. Otherwise `no clear change`, `not enough samples`, `no history yet` or `improvement`. `canary report` exits 1 only on a regression.

## 14. Testing strategy

- Everything runs offline under `uv run pytest`: `FakeBackend` for hardware, `FakeAdapter` for agents, in-memory or temp-dir SQLite, temp git repositories created by the tests themselves.
- Vendor CLI adapters are tested against stub executables written by the tests into a temp directory (never the real CLIs).
- Transcript tests read only `tests/fixtures/`, which holds synthetic data.
- No test opens a socket or imports `pynvml` hardware calls; the NVML probe is tested through an injected fake module.
- Each requirement in the v1 definition of done has a named test (listed in `STATUS.md`).

## Vendor throttling

A lane budget_minutes is a self-declared throttle based on elapsed and reserved minutes. It cannot measure subscription balances. Failed CLI calls matching a case-insensitive substring in exhaustion_patterns (RESOURCE_EXHAUSTED, 429, rate limit, usage limit by default) return to the queue without consuming an attempt. An empty list disables matching. The hold lasts until the quota window resets, or 15 minutes without a window. Set cooldown_minutes to override either. Workers share the hold in SQLite. Already running calls can finish. Use run --watch for automatic resumption.

## Shared accounts

Set account on every member lane and define [accounts.NAME] with max_parallel and/or budget_minutes. Each running reservation uses the greater of its estimated minutes and elapsed window minutes. Completed usage counts elapsed window minutes. Both are multiplied by the current lane cost_weight (default 1). These shared limits also apply to ignore cards. Set window_minutes and anchor explicitly for independent account resets. Otherwise the common member window applies, falling back to 300-minute windows from 1970-01-01 UTC when no lane defines one.

### Mining limits in fix round 1

The reader extracts literal command fields and literal calls to recorded exec_command helpers. Dynamic JavaScript, substitutions, redirections and directory changes are not executed. A simple pipeline counts as one step and uses subprocess pipes. Its programs must be executables on PATH. Shell-only cmdlets need a separate wrapper. Review pipelines and project-code runners before enabling them. Old automatically enabled tools reclassified as write return to proposed on migration. Replay compares arguments to recorded calls without starting any processes.

Savings count call text, an estimated response envelope per round trip and intermediate outputs re-read on later turns. This assumes full context retention of the recorded output (clipped at 2000 characters). These are estimates and can overstate savings for cached or truncated contexts.

### Canary comparisons in fix round 1

Each answer uses the mean of three deterministic simulations (seed, seed + 1 and seed + 2). The rating task tests early placement, stable play and a mid-season strength change. New comparisons exclude legacy single-seed runs and different seeds. History retains all samples.

Bootstrap bounds use a Bonferroni correction across the three tasks. For verdicts each interval extends at least 0.015 on either side of the mean. A change requires a gap of at least 0.03 between these bounds and the configured minimum sample counts. This limits sensitivity to small changes.

Use trefoil canary baseline --model MODEL --tag NAME to freeze the latest comparison runs, or --reset to begin a new pool. One baseline is active per model. Calls run in separate temporary Git repositories outside the project. Above [canary] confirm_over (default 10), a live batch must be confirmed first. A scratch repository does not sandbox a vendor CLI or disable global instructions.
