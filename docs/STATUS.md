# Status

Handoff packet for the next session. Written at the end of the session that built v1 (M1 to M4) on branch `fable/v1`, pull request #1 into `main`. Read `docs/REQUIREMENTS.md` first, then this file, then `docs/DESIGN.md` (what exists and where) and `docs/DECISIONS.md` (why, D1 to D32). Open questions for the project owner are in `docs/PROPOSALS.md` (P1 to P12).

## Done

All four v1 milestones are implemented and every test passes. Nothing is half-built.

- **M1 Foundation.** Task cards (`cards.py`), config (`config.py`), SQLite queue with crash recovery (`store.py`, `jobqueue.py`), admission control by resource class, hardware thresholds and quota windows (`scheduler.py`, `quota.py`, `hardware/`), adapters for the Claude Code, Codex and Gemini CLIs plus a fake (`adapters/`), acceptance gate (`gate.py`), worker loop (`runner.py`), outcome records (`outcomes.py`), `trefoil submit | status | run | doctor`.
- **M2 Handoffs and hygiene.** Handoff packet per finished job and `handoff_to` chains (`handoff.py`), project map with slices and staleness (`projectmap.py`), hygiene check for instruction files, skills and workflows with a proposed diff (`hygiene.py`), `trefoil handoff | map | hygiene`.
- **M3 Crystallizer.** Redaction before parsing, Claude Code and Codex transcript readers, sequence mining, tool proposals with input schema and replay cases, read-only/write classification, registry with approval, retirement and review flags, token-savings report (`crystallizer/`), one MCP server on the official SDK with on-demand loading (`mcp_server.py`), `trefoil crystallize | tools | mcp` (`cli_tools.py`).
- **M4 Canary analyzer.** Three simulation-scored tasks, N-sample runs through a lane or from a recorded answers file, seeded bootstrap confidence intervals, per-model history, regression rule (`canary/`), `trefoil canary` (`cli_canary.py`).
- **Documents.** `docs/DESIGN.md`, `docs/DECISIONS.md`, `docs/PROPOSALS.md` are current with the code.

Definition of done, item by item, with the test that proves it:

| Requirement | Test |
| --- | --- |
| `uv run pytest` passes with no GPU and no vendor CLIs | the whole suite; hardware comes from `FakeBackend`, agents from `FakeAdapter` or stub executables the tests write |
| `trefoil doctor` shows GPU, CPU, RAM and found CLIs | `tests/test_cli.py::test_doctor_shows_gpu_cpu_ram_and_which_agent_clis_were_found`, `::test_doctor_works_without_a_gpu` |
| Two `gpu-heavy` tasks run one after the other | `tests/test_runner.py::test_two_gpu_heavy_tasks_run_one_after_the_other_never_together` |
| The gate refuses a task with missing evidence | `tests/test_gate.py::test_gate_refuses_a_task_whose_evidence_is_missing`, `tests/test_runner.py::test_task_with_missing_evidence_is_refused` |
| Crystallizer proposes a tool with a passing replay test from the fixtures | `tests/test_registry.py::test_definition_of_done_fixtures_propose_a_tool_with_a_passing_replay_test` |
| Canary report with confidence intervals from recorded or fake outputs | `tests/test_cli_m4.py::test_definition_of_done_report_with_confidence_intervals_from_recorded_outputs`, `::test_run_asks_the_lane_n_times_per_task_and_records_model_and_settings` |

## Evidence

All commands were run on Linux (x86_64), Python 3.13.18, uv 0.11.32, no GPU, in a fresh clone of branch `fable/v1`. **Nothing was run on Windows** (see Pitfalls).

```
$ uv run pytest
357 passed in 13.64s
```
0 failed, 0 skipped, 0 errors. The suite was run before every commit.

```
$ uv run trefoil doctor
Trefoil 0.1.0 doctor
Project:  /home/claude/trefoil
Config:   no trefoil.toml found, using defaults
Python:   3.13.18 on Linux-6.18.44-fc-v1607-x86_64-with-glibc2.39

Hardware (backend: system)
  CPU: 0%
  RAM: 0.4 / 15.7 GB (2%)
  GPU: none detected (NVML not available (no NVIDIA driver or GPU?): NVML Shared Library Not Found)

Agent CLIs
  claude  found      /opt/node22/bin/claude
  codex   not found  (looked for 'codex' on PATH)
  gemini  not found  (looked for 'gemini' on PATH)

Queue:    empty
```

```
$ uv run trefoil --project /tmp/dod crystallize mine tests/fixtures/transcripts
Read 5 session(s) with shell commands from 5 file(s) (3 claude, 2 codex).
Redacted 3 secret-like value(s) before analysis.
new    git_status_log_uv_run_pytest  [read-only, enabled]  seen 5x in 5 sessions (claude, codex)  replay passed  saves ~32 tokens per use
new    git_fetch_checkout_pull  [write, proposed]  seen 4x in 4 sessions (claude, codex)  replay passed  saves ~29 tokens per use
1 tool(s) wait for your approval. Read one with `trefoil tools show NAME`, enable it with `trefoil tools approve NAME`.

$ uv run trefoil --project /tmp/dod crystallize replay
PASS  git_fetch_checkout_pull  (3 recorded run(s))
PASS  git_status_log_uv_run_pytest  (1 recorded run(s))
2 passed, 0 failed
```

```
$ uv run trefoil --project /tmp/dod canary score tests/fixtures/canary/answers-baseline.json
Mean score [95% confidence interval], latest run against the model's earlier runs:
fixture-model-1
  adaptive-opponent  0.960 [0.940, 0.980] (n=5)  history none  no history yet
  pity-curve  0.954 [0.940, 0.967] (n=5)  history none  no history yet
  rating-schedule  0.659 [0.646, 0.667] (n=5)  history none  no history yet
```
Scoring `answers-regressed.json` afterwards reports `regression` for `adaptive-opponent` only and exits 1.

The MCP server was exercised two ways inside the suite: in-process with the SDK's `Client` (`tests/test_mcp_server.py`) and as a real child process over stdio (`tests/test_cli_m3.py::test_the_stdio_server_answers_a_real_client_over_pipes`).

What was **not** verified by running it: any real vendor CLI (no job was ever handed to a real `claude`, `codex` or `gemini`), any real transcript (the readers have only seen the synthetic fixtures), NVML with a real GPU, and Windows.

## Not done

Inside the v1 milestones, nothing is known to be missing. Outside them, or deliberately left open:

- **Model profiles and domain packs** (requirements sections 7 and 9) are not built. They are not assigned to any milestone; see P1.
- **Gemini transcript reader.** M3 says "Claude Code and Codex first"; only those two exist.
- **Routing from outcomes.** Outcomes are recorded per lane, role and task type, but nothing reads them to choose a lane yet.
- **Windows CI.** No workflow was added (P5). The Windows half of the definition of done is unproven.
- **Registering the MCP server with the CLIs.** `trefoil mcp config` prints the entry; the user adds it (P10, D26).
- **Mining shell constructs and failed steps** (`cd x && make`, pipes, a test run that fails first) is not supported (P11, D22).
- **Quota usage read from the vendors.** Quota windows count only the minutes of Trefoil's own runs (P3, D6).
- The pull request is not merged. Nothing was published to PyPI, and no repository setting was touched.

## Pitfalls

Environment and process:

- Run tests with `uv run pytest` from the repository root. `tests/conftest.py` holds the shared helpers; tests import them with `from conftest import ...`.
- Commits were kept green one by one: when you split work across commits, add only the files that belong and run the suite first.
- State lives in `.trefoil/state.sqlite` (schema version 3, `store.SCHEMA_VERSION`). To add a table, append it to `_SCHEMA` with `IF NOT EXISTS` and raise the version; there is no per-version migration code yet, so changing an existing table needs one.
- The generated `docs/PROJECT_MAP.md` and `.trefoil/` are not committed. `trefoil hygiene check` on this repository reports four `no-reason` findings in `AGENTS.md`; that file was left alone on purpose.

Things that work in tests but are unproven in the real world (check these first):

- **Windows.** Everything was developed and run on Linux. Code avoids POSIX-only APIs, but process handling (`procs.py`, `adapters/cli.py`), `.cmd`/`.bat` launching (`crystallizer/tools.py`), path separators in the project map and the stdio MCP test have never run on Windows 11.
- **Vendor CLI flags.** The default commands (`claude -p --output-format json` with the prompt on stdin, `codex exec -`, `gemini` reading stdin) were written from documentation knowledge and tested only against stub executables. A wrong flag shows up as every job `failed`. Each lane's command can be overridden in `trefoil.toml` (`lanes.<name>.command`). Headless Claude Code also needs a permission mode chosen by the user; Trefoil sets none.
- **Transcript formats.** The readers accept the Claude Code project-log shape and the Codex rollout shape as modelled in `tests/fixtures/transcripts/`. Real logs may differ by version; an unknown shape is skipped with a note, not an error. Never point a test at real logs.
- **Token savings** are a four-characters-per-token estimate of call text only (D15). Treat the numbers as relative.

Behaviour that may surprise:

- While any hardware threshold is crossed, no job of any class is admitted (P8).
- `diff_paths` evidence counts files that were already dirty or untracked before the job started.
- A `handoff_to` that fails at run time (for example the next card was deleted) is logged, not retried. The agent's part of a packet depends on it printing the `<<<TREFOIL-REPORT` block; without it the packet says so.
- Hygiene findings are word-level heuristics; only same-file duplicate list items are auto-fixed (D20). Map section markers cannot hold paths with spaces or commas.
- The read-only allowlist (`crystallizer/classify.py`) treats test runners as read-only (D24) and auto-enables such tools by default. Set `[crystallizer] auto_enable_read_only = false` to require approval for everything.
- Redaction over-hides on purpose (D27); a command with a redacted value is never mined. Commands containing a backslash are not mined either.
- Crystallized tools run from the project root with a 300 s timeout per step and no shell. An input value that starts with `-` is refused unless the tool passes it behind a fixed prefix such as `--flag=`.
- `tools review` calls a model "newest" by its first session in the mined transcripts (P9).
- Canary: one simulator seed is used for all samples (`[canary] seed`), so scores are comparable only between runs with the same seed. `canary run` spends real quota (samples x 3 agent calls) and needs the lane's CLI. The model identifier comes from `--model` or the lane config and is `unknown` otherwise (P12). The `adaptive-opponent` simulation is the slowest part of the suite (about 0.1 s per answer).
- `mcp>=2.3,<3` is pinned because the server uses the low-level `Server` callbacks of SDK 2.x; the low-level server does not validate arguments, so `crystallizer/tools.validate_inputs` does.
