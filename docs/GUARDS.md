# Guards and failure classes

A guard turns a failure that happened into a rule the code enforces, with its own tests (requirement v1.1 item 1, D36). This page lists the built-in guards, the declarative rule format for project guards, and the failure classes. Design: `GOVERNOR.md` section 5. Code: `trefoil.guards`, `trefoil.failures`.

## Actions

| Action | Effect |
| --- | --- |
| `refuse` | The task is not accepted (at submit). |
| `hold` | The task is not started yet (at admission). |
| `warn` | The task runs; the warning is shown and logged. |
| `require:<file>` | The task waits until a file of that name is in its task folder (an owner approval). The hit is kept with `satisfied = true` once the file is there, so the decision log shows the approval. |

`verdict(hits)` gives the strongest effect: `refuse` > `require` > `hold` > `warn` > `pass`. A guard that raises an error becomes a hit of its own (`hold` for blocking guards, `warn` for warning guards), so a broken guard is never skipped silently.

## Built-in guards

Every built-in guard ships with pass and fail examples; `test_examples(BUILTIN_GUARDS)` runs them (and `tests/test_guards.py` runs them on every test run). Settings are the plain keys of `[guards]` (see below).

| Guard | Incident (generic) | Detects | Action | Test (examples) |
| --- | --- | --- | --- | --- |
| `effort-missing` | A batch ran at whatever tier a template defaulted to, because no card stated its effort. | `profile.effort` is missing or not a known tier, or `effort_source = "planner"` with no `effort_reason`. | refuse | fail: no effort; planner choice without a reason; unknown tier. pass: `medium`; planner choice with a reason. |
| `effort-streak` | Many submissions in a row used one effort tier copied from a template, whatever the task. | `history` events of the `effort_streak_at` kind inside `effort_streak_minutes` (30) ending in a run of the same effort, this one included, of `effort_streak` (5) or more, with no `same_effort_reason` and no `SAME_EFFORT_OK.txt`. `release` (default): the governor's own releases on this lane; `submit`: submissions; `off`: the guard does not apply. | refuse | fail: four earlier `high` releases on the lane in 20 min plus this one; the same with submits at `submit`. pass: a different tier breaks the run; a stated reason or `SAME_EFFORT_OK.txt`; older releases outside the window; releases on another lane; submits at `release`; `off`. |
| `time-box-missing` | A long job ran for many hours because its brief had no stop point. | No "time box" in the brief (also 时间盒, 时限) and no positive `profile.time_box_minutes` or `profile.max_minutes`. | refuse | fail: "keep going until every test passes". pass: `TIME BOX: 45 minutes`; `time_box_minutes = 45`. |
| `time-box-absolute-clock` | A queued job's time box was a clock time that had passed before the job even started. | The time-box line, or the line after a time-box heading, holds a clock time, a date, am/pm, "from now", tonight/tomorrow or a Chinese clock time (今晚, 3点前). | refuse | fail: "stop by 03:15", "two hours from now", "before 11pm", "今晚 23:00 前". pass: "90 minutes from the run's own start". |
| `rework-round-budget` | A work package went through round after round of rework without anyone deciding it should. | The round number from `profile.round`, the folder name (`_r3`, `round-3`) or the brief (`Round: 3`, 第3轮) is above `round_budget` (2). | `require:ROUND_OK.txt` | fail: folder `fix_door_r3`; brief `Round: 4`; `round = 3`. pass: `_r2`; `_r3` with `ROUND_OK.txt`; `r2d2_model` (not a round). |
| `restart-same-goal` | A running job was cancelled and relaunched again and again with small brief changes. | `cancel` events in `history` for the same goal (normalised) or the same folder family within `restart_window_hours` (24), at least `restart_limit` (2). | `require:RESTART_OK.txt` | fail: two cancels of the same goal in 5 h; two cancels of `login_r1` when submitting `login_r2`. pass: one cancel; one inside the window; approval present. |
| `premium-model-needs-approval` | Bulk work burned the most expensive model because a tier or a fallback resolved to it unnoticed. | `profile.effort` in `premium_efforts` (max, ultra, persistent), or `profile.model` or any `profile.fallback_models` entry matching `premium_models` globs. | `require:PREMIUM_OK.txt` | fail: effort `ultra`; a premium model on a fallback. pass: standard model; `max` with `PREMIUM_OK.txt`. |
| `failover-to-costlier-lane` | A job that ran out of quota failed over to a more expensive lane without anyone approving the cost. | `profile.failover_from` and `profile.lane` compared by `lane_costs` (from the lanes' `cost_weight`, default 1). | `require:FAILOVER_OK.txt` | fail: cost 1 to cost 5. pass: equal cost; approval present. |
| `duplicate-goal-running` | Two agents worked on the same goal or the same folder at once and overwrote each other. | A `snapshot.running` entry with the same task folder, or the same goal once case, punctuation and round markers are removed. The task's own `profile.id` is skipped. | refuse | fail: same goal on another lane (`r2` ignored); same folder. pass: different goal and folder; the task itself. |
| `disk-floor` | A heavy-output job filled the system disk and stalled every other job. | `snapshot.disk_free_mb` minus `profile.output_mb` below `disk_free_mb_min` (0 = off). | hold | fail: 40 GB free, 50 GB floor; 60 GB free minus a 20 GB output. pass: 80 GB free; floor off. |
| `lane-script-changed-while-running` | A lane's launch script was edited in place while jobs were running it, and they broke mid-run. | A `snapshot.running` task on this lane whose `script_hash` (at start) differs from `snapshot.script_hashes[lane]` now. | warn | fail: started with `h1`, script is now `h2`. pass: unchanged; another lane. |
| `brief-scope-vs-allowed-writes` | A brief asked for writes outside the task's declared write list, so the job stopped or wrote where it should not. | Write targets outside `profile.allowed_writes` (globs) and the task folder. A target looks like a path (a file extension of 1-6 ASCII letters and digits, a trailing `/` or folder glob, or a drive / root / `./` start with two or more parts; not a locale list such as `zh-Hans/zh-Hant/en/ja`, an extension list such as `.cpp/.inl/.h`, a bare `/` or words with slashes) and stands in a write context: a Files / Allowed / Output / Proof / Done-when line or section (文件, 输出, 证明, 验收 ...) or after a write verb (write, create, save, output, add, update ...; 新建, 写入, 输出 ...). Context / Read / See / References sections and lines (参考, 背景 ...), paths right after "from", "read", "see", and paths after a read cue in the same clause are inputs. An absolute path is compared with the absolute entries (relative ones placed under `profile.project_root`); a relative path passes when it lands inside an entry or the task folder as written, under the task folder, under `profile.project_root` or under any absolute entry, so only a `..` that climbs out fails. Also `profile.done_paths`, the files the card's `done_when` checks need (`file_exists`, `file_matches` without `sha256`, `test_report`, `screenshot`): these are read from the project root, as the gate reads them, and must be inside an entry or the task folder as written. The quoted regex of a described check (`matches the pattern '...'`) is not read as a path. | refuse | fail: "update `src/app/config.py`" with `out/**`; an Outputs list with `build/logs/run.txt`; "save the log to `/var/log/run.log`" with only the task folder. pass: reads from `docs/`, writes to `out/`; a bare file name; a locale list and an extension list; `PROOF/J02/key_conflicts.csv` under the task folder and a folder named only in Context; `done_paths` inside the write list or the task folder. fail also: `done_paths` with `proof/run.xml` and only `out/**`. |
| `unsourced-conditional-rules` | A brief carried "if X, skip Y" rules nobody had decided, and the worker used them to skip work. | "if ..., instead / skip / fall back ..." clauses (and 如果...就 / 跳过) with no match for `citation_pattern` (D12, "decision:", "owner rule", "source:", 决定 ...). | warn | fail: "If the import fails, skip the preview step"; "如果导入失败，就跳过预览步骤". pass: the same rule citing D12; no conditional. |
| `review-evidence` | A review was scored from thumbnails and the worker's own score, and broken items passed. | `records.review`: fewer evidence images than items, an image whose long edge is below `min_evidence_px` (1280) or that is a thumbnail or contact sheet, or `score` equal to `self_score`. | refuse | fail: one 1024 px sheet for three items with the self-score copied; a contact sheet. pass: one full-size image per item and an independent score. |
| `reviewer-leniency` | A reviewer who also directed the work scored it consistently higher than an independent verifier. | Mean of `records.review.reviewer_score` minus `verifier_score` (numbers or per-item lists) at or above `leniency_threshold` (0.3). | warn | fail: reviewer 0.47 above on average. pass: 0.1 above; no verifier score. |
| `banned-asset-in-manifest` | An asset the owner had banned came back in a later package. | `records.manifest` names (strings, or `name` / `path` / `id` entries, or `{assets = [...]}`) matching `deny_assets` globs, ignoring case. | refuse | fail: `SM_Placeholder_Tree` against `*placeholder*`. pass: no match; empty deny list. |
| `public-action-needs-approval` | A job published or deployed something public that the owner had not chosen. | `task_type` or `category` in `public_task_types`, or publish / deploy used as a verb ("deploy it", "publish the package"), release the build; "go live" and 上线 only when the same clause names a public target (site, store, production, server, …), because inside a product they usually mean "switch a feature on"; text in 「」/『』 quotes is someone's words and is ignored, `npm publish`, `docker push`, `gh release create`, 发布, 上架, unless negated in the same clause. Pushing a branch is not a public action by default; add a project rule if it is for you. | `require:PUBLIC_OK.txt` | fail: "deploy it to production"; `npm publish`; `task_type = "publish"`; "发布到线上". pass: "Do not publish anything"; approval present; "Release the lock", "Fix the deploy script and push the branch". |

Approval files are plain files the owner puts in the task folder. A guard only sees the folder listing, so it cannot tell who wrote the file; keep agents' write lists away from approval file names.

## The guard context

`GuardContext` is everything a guard may read. Built by the governor for each task, or from a plain mapping (`context_from_dict`) in examples:

| Key | Content | Read by |
| --- | --- | --- |
| `brief` | the card or brief text, goal included | time box, scope, conditionals, public actions, rounds |
| `folder` | the task folder | rounds, restarts, duplicates, scope |
| `files` | the task folder listing (relative paths, `/`) | approval files, `files_missing`, `files_present` |
| `profile` | `lane`, `effort`, `effort_source`, `effort_reason`, `same_effort_reason`, `goal`, `id`, `task_type`, `category`, `round`, `time_box_minutes`, `max_minutes`, `model`, `fallback_models`, `failover_from`, `allowed_writes`, `project_root` (absolute; the governor sets it with `allowed_writes`), `done_paths` (the files the card's `done_when` checks need), `output_mb`, `resources` | most guards |
| `snapshot` | `running` (list of `{id, goal, folder, lane, script_hash}`), `script_hashes` (`{lane: hash}`), `disk_free_mb` | duplicates, disk floor, lane scripts |
| `history` | recent events: `{kind, at or minutes_ago or hours_ago, goal, folder, lane, effort, task_type, state}`; kinds used here are `submit`, `release` and `cancel` | effort streak, restarts, `history_count` |
| `records` | structured files from the task folder: `review` (`items`, `evidence`, `score`, `self_score`, `reviewer_score`, `verifier_score`), `manifest` | review guards, deny list |
| `settings` | guard settings (below); examples start from the defaults | built-in guards |
| `now` | an aware date-time; examples default to a fixed moment | time windows |

## Settings: `[guards]`

```toml
[guards]
effort_streak = 5            # releases (or submissions) in a row at one effort that need same_effort_reason
effort_streak_minutes = 30
effort_streak_at = "release" # release: the governor's own releases per lane | submit: the owner's submit tool | off
round_budget = 2             # rounds above this need ROUND_OK.txt
restart_limit = 2            # cancelled runs of one goal inside the window that need RESTART_OK.txt
restart_window_hours = 24
premium_efforts = ["max", "ultra", "persistent"]
premium_models = []          # glob patterns of model names, e.g. ["*-premium"]
lane_costs = {}              # defaults to each lane's cost_weight
disk_free_mb_min = 0         # defaults to [hardware.thresholds] disk_free_mb_min; 0 = off
min_evidence_px = 1280
leniency_threshold = 0.3
deny_assets = []             # owner deny list, glob patterns
public_task_types = ["publish", "deploy", "release"]
citation_pattern = '...'     # regex for a cited decision
disabled = []                # built-in guards to switch off
```

Every problem in the table is reported at once.

## Project guards: `[[guards.rules]]`

```toml
[[guards.rules]]
name = "time-box-required"
incident = "a job ran nine hours with no stop point"
action = "refuse"                       # refuse | hold | warn | require:<file>
reason = "give every brief a time box"  # optional; defaults to the incident
when.brief_missing = "(?i)time ?box"
examples.pass = [{ brief = "TIME BOX: 45 minutes" }]
examples.fail = [{ brief = "Fix it." }]
```

All matchers given in `when` must hold for the rule to fire:

| Matcher | Fires when |
| --- | --- |
| `brief_regex` | the regex is found in the brief |
| `brief_missing` | the regex is not found in the brief |
| `folder_regex` | the regex is found in the task folder path (`/` separators) |
| `files_missing` | any listed glob matches no file in the task folder |
| `files_present` | any listed glob matches a file in the task folder |
| `lane_in` | the task's lane is listed |
| `effort_in` | the task's effort is listed |
| `resources_in` | the task declares a listed resource (`slot:engine`, `vram_mb:6000`, or a bare kind such as `vram_mb`) |
| `history_count` | `{same_goal_within_minutes = M, n = N, kinds = [...]}`: at least N history events (of those kinds, if given) of the same goal or folder family within M minutes |

A rule must carry `examples.pass` and `examples.fail`, each a non-empty list of contexts (the keys in the context table above). A rule without them is rejected at load time (D36). A rule name may not reuse a built-in name. `trefoil guards test` runs every guard's examples.

## Failure classes

`failures.classify(exit_result, log_tail, final_text)` returns `FailureClass(kind, evidence, reset_hint)`. The checks run in this order; the first match wins.

| Kind | Detected by | Default handling |
| --- | --- | --- |
| `cancelled` | cancelled flag, queue result `Killed`, exit code -1073741510 / 3221225786 (Windows 0xC000013A, `STATUS_CONTROL_C_EXIT`), 130 / -2 (SIGINT), 143 / -15 (SIGTERM) | `none` |
| `time-box` | timed-out flag, exit code 124, "time box reached", "reached max turns" | `warn` |
| `quota` | "usage limit", "out of credits", `RESOURCE_EXHAUSTED`, "insufficient quota", "too many requests", "rate limit exceeded", 额度用完; `429` only on a line with rate-limit context; plus the lane's own patterns | `hold_lane_until_reset` |
| `content-filter` | "content policy", "content filter", `finish_reason: content_filter`, "blocked by ... safety", "violates ... usage policy", 内容安全拦截 | `hold_for_rewording` |
| `lock-timeout` | "timed out waiting for ... lock", "could not acquire ... lock", 等待锁超时 | `requeue_later` |
| `build-broken` | "build failed", compiler error codes, "fatal error", `make: ***`, "build ... exit=N", 编译失败 | `block_dependents` |
| `transient` | connection resets, `ECONNRESET`, 502/503/504/529, "overloaded", "internal server error", "try again later" | `retry_once` |
| `declined` | the answer refuses the task itself: "I can't help with", "I'm unable to assist", "I won't do that", "I can't provide this", "I must decline", 我无法帮助, 我不能协助, 我无法完成这个任务 (not "I'm unable to reproduce it" or "I cannot write to that folder") | `reroute` |
| `punted` | the answer only refers elsewhere (contact support, visit a repair shop or service center, hire a professional; 请联系客服, 前往维修店, 送修, 售后) with no concrete step | `reroute` |
| `unknown` | none of the above and the exit was not clean | `propose_guard` |
| `ok` | clean exit and the answer neither declines nor punts | `none` |

After a clean exit (code 0) the log is not searched: a rate limit the CLI retried, or a compile error fixed later in the run, is not a failure. Only the final answer is read then (declines and punts, and a short answer that is itself a quota or filter message).

**Punts and technical limits (D38).** An answer is a punt only when its sole advice is a referral. It is not a punt when it gives a concrete step (code, a command, a menu path such as `Settings > Battery`, a key combination, or a sentence that starts with an action verb, in English or Chinese), or when it states a technical limit with evidence (an error message or output quote, an error code, a version, a documentation reference). The same evidence turns a refusal phrase into a technical fact rather than a decline.

**Guard proposals.** `failures.propose_guard("unknown", evidence, state_dir)` counts unclassified failures by a normalised signature (numbers, paths, hex and quotes removed) in `.trefoil/proposals/unknown_failures.json`. On the second sighting it writes `.trefoil/proposals/<slug>.toml`: a draft `[[guards.rules]]` with draft examples that already agree with it, plus the evidence as comments. The commander edits it, runs `trefoil guards test`, and accepts it with `guards.accept_proposal(root, name)` (`trefoil guards accept NAME`), which appends the rule to `trefoil.toml` only if it loads and its examples behave.
