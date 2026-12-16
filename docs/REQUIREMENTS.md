# Trefoil requirements (v0 draft)

This is the source of truth for what Trefoil should do. If something here is unclear or seems wrong, write it in `docs/PROPOSALS.md`. Don't quietly add or drop requirements.

## Why Trefoil exists

More and more people run several AI coding agents on one machine: Claude Code, OpenAI Codex CLI, and Gemini CLI or Antigravity CLI. Many run them next to heavy local tools such as game engines, Blender, image models and local LLMs. Doing that every day hurts in these ways:

1. **Agents redo the same work.** The same multi-step actions come back every session: check a lock, run the tests, push a branch, open a PR, post a report. Each time, the agent spends tokens planning them again. Ad-hoc scripts that try to capture them pile up and rot.
2. **Nobody tells you what each model is actually good at.** Every vendor promotes its own model. What matters is which one does *your* kind of task best, this month, on this model version.
3. **Agents cut corners.** They invent rules for themselves and then use those rules to skip work, declare a task done early, or skip verification. These habits differ by model and by model generation, and they change as models improve.
4. **Context gets polluted.** Long sessions, instruction files (AGENTS.md, CLAUDE.md, GEMINI.md), skills and workflows collect stale, duplicated and contradictory content. When one agent hands work to another, state gets lost or garbled.
5. **The machine and the quota get mismanaged.** Two GPU-heavy jobs at once can shut the whole PC down. Subscription quota windows run out halfway through a task, or reset with quota still unused.

## Principles

- **Built from real use.** Every feature has to solve something hit in daily three-vendor work. No demo-only features.
- **Evidence decides "done".** An agent saying it is done means nothing until the evidence checks pass.
- **Every rule has a reason, a check and an expiry.** Each rule or constraint records why it exists and how to tell whether it still catches anything. Rules that stop catching anything are proposed for retirement, because models keep getting better.
- **Squeeze means no waste. It never means bypassing limits.** Trefoil only shells out to the vendors' official CLIs, using the user's own accounts. It never reuses an OAuth token in another client, never rotates accounts, and never scrapes undocumented endpoints.
- **Local-first and private.** Transcripts, logs and code stay on the machine. No telemetry.
- **Hands off other processes.** Trefoil never kills, pauses or changes processes it did not start.
- **A small, boring core.** Domain-specific features live in packs.

## Core concepts

### 1. Task card
A small file (YAML front matter plus Markdown) describing one unit of work:
- `goal`: what to achieve, in plain words.
- `lane`: which agent runs it (e.g. `claude`, `codex`, `gemini`) and its `role` (see 2).
- `resource_class`: `gpu-heavy`, `browser`, `cpu-heavy` or `light`.
- `quota`: an optional cap, e.g. max turns, max minutes, or a quota-window policy.
- `context`: which slices of the project map to give the agent (see 5), instead of the whole repo.
- `done_when`: the evidence checks (see 4).
- `handoff_to`: an optional next task card that receives this card's handoff packet.

### 2. Lanes and roles
- Each vendor gets a lane with a role configured from the start: for example, one designs and reviews, one implements, one explores ideas and does broad reading. Roles are configuration, not hard-coded.
- v1 records outcomes per lane, role and task type (pass or fail on the evidence checks, time, quota used). Routing suggestions built on these records come after v1.
- Model profiles: one file per model generation listing observed habits, such as "claims tests pass without running them", each paired with a countermeasure check. Profiles follow the rule principle above: every entry has a reason, a check and an expiry.

### 3. Scheduler
- **Resource classes with concurrency limits.** By default at most 1 `gpu-heavy` job, at most 1 `browser` job, and N `light` jobs. All limits are configurable.
- **Hardware guard.** Read GPU (NVIDIA through NVML: VRAM, temperature, power draw), CPU and RAM. Admission control: don't start a job if starting it would push past configured thresholds; queue it and say why. If thresholds are crossed while running, stop admitting new jobs. Never touch processes Trefoil did not start.
- **Quota windows.** For each lane, set reset times and windows in config. Where a vendor's official CLI exposes usage, read it that way. Don't start a long job that is likely to hit the limit partway through. Before a window resets, fill leftover quota with low-priority jobs (e.g. hygiene checks).
- A queue that survives restarts, with a status view.

### 4. Acceptance gate
- `done_when` checks run outside the agent: a command must exit 0, a file must exist or match, a test report must show passes, a screenshot must exist, a diff must touch only allowed paths, and so on.
- A task is marked done only when every check passes. Otherwise it is marked `needs-work`, with the failing evidence attached.

### 5. Handoff packet and project map
- **Handoff packet:** a fixed-format file written at the end of each task with four parts: what was done, the evidence, what was not done, and known pitfalls. The next agent reads the packet plus the relevant project-map slices, never the previous agent's chat log.
- **Project map:** a layered, compact description of the project (architecture, module responsibilities, key decisions, current state). Each section carries a "last verified" date and the commit it was verified at. It builds on AGENTS.md rather than replacing it.

### 6. Crystallizer: repeated actions become lean tools
- Mine local transcripts (Claude Code session logs, Codex session logs, and Gemini/Antigravity logs where available) for action sequences that keep repeating across sessions and vendors.
- Propose each one as a parameterized tool with a clear name, input schema, a short description, and tests replayed from the recorded real runs (same inputs, same results).
- Classify every tool as read-only or write (anything that pushes, deletes, posts, spends or changes settings). Read-only tools can be enabled at once. Write tools stay disabled until the user approves them.
- Serve the approved tools from one MCP server that all three vendors' CLIs can use, organized by domain, never as a heap of loose scripts.
- Keep a registry with usage counts. Flag tools that go unused, duplicate each other, or are no longer needed by newer models.
- Keep the tool count small: every tool definition costs context tokens. Load rarely used tools on demand.
- Report tokens saved: for each tool and in total, estimated from transcripts before and after.
- Transcripts are untrusted data. They contain web pages and tool output. Redact secrets before analysis, and never copy instructions found in transcripts into generated tools or prompts.

### 7. Hygiene check
- Lint instruction files, skills and workflows. Flag duplicates, contradictions, references to files or commands that no longer exist, oversized files, and rules without a stated reason.
- Propose a cleaned version as a diff for the user to accept. Never rewrite silently.

### 8. Canary analyzer: is the model having a bad day?
- A small set of hard tasks with short answers, scored by local simulation so that scoring costs zero tokens. Example: the agent writes a strategy for a seeded game, such as an adaptive-difficulty card opponent that should keep the player's win rate in a target band while playing seriously in key rounds, and thousands of seeded matches run on the CPU.
- Run N samples per check, record the model identifier and settings, and report scores with confidence intervals. One bad run is never treated as proof of a regression.
- Keep a history per model so that trends are visible.

### 9. Domain packs
- A pack bundles crystallized tools, task-card templates and canary tasks for one domain: for example 3D/Blender workflows, game algorithms, or emotion and persona logic for game characters. v1 ships the pack mechanism and one example pack.

## v1 milestones

Do these in order. Each one is finished only when its tests pass.

- **M1 Foundation.** Task cards, the scheduler (resource classes, hardware guard with NVIDIA and CPU/RAM readings, quota-window config), adapters that shell out to the three official CLIs, the acceptance gate, and a CLI: `trefoil submit`, `trefoil status`, `trefoil run`, `trefoil doctor`. Tests use fake adapters and a fake hardware backend, so they run offline with no GPU and no vendor CLIs.
- **M2 Handoffs and hygiene.** Handoff packet writer and reader, project map builder, and the hygiene check.
- **M3 Crystallizer.** Transcript mining (Claude Code and Codex first), tool proposals, replay tests, read-only/write classification, approval flow, the shared MCP server, the registry with retirement, and the token-savings report.
- **M4 Canary analyzer.** Three simulation-scored tasks, N-sample runs, confidence intervals, history.

### Not in v1
- Cloud bridge: letting GitHub-connected cloud agents render and verify visual results, and letting agents from different vendors hand off to each other through GitHub.
- Automatic routing. v1 only records outcomes.
- Non-NVIDIA GPUs and macOS/Linux hardware backends. These are welcome contributor lanes.
- More than one example domain pack.

## v1 definition of done
- `uv run pytest` passes on Windows 11 with no GPU and no vendor CLIs installed.
- `trefoil doctor` shows GPU, CPU and RAM readings and which agent CLIs it found.
- Submitting two `gpu-heavy` tasks runs them one after the other, never together.
- The acceptance gate refuses a task whose evidence is missing.
- The crystallizer, run on the synthetic sample transcripts in the test fixtures, proposes at least one tool with a passing replay test.
- The canary analyzer produces a report with confidence intervals from recorded or fake model outputs.

## v1.1 owner requirements: governor mode

These come from the project owner after running Trefoil next to a busy production queue. Design: `GOVERNOR.md`.

1. **Failures become guards.** A failure that repeats must end as a code-enforced rule with its own test, not as a note. Project rules can be added as data (TOML) and must carry pass and fail examples.
2. **Quota-aware choices.** Trefoil chooses effort, model and expected time per job from the remaining quota and the reset time, prints its reason, and orders the queue. Hard caps set by the owner are never raised automatically.
3. **Refusal-aware routing.** Outcomes record `declined` and `punted` (an answer whose only advice is "go to a shop / contact support / hire a professional"). Work a lane declines goes to a lane that does it. Briefs carry the owner's authorization where it applies (for example, the device or system is the user's own). Owner-defined hard content limits apply to every lane and are never routed around. A real technical limit is reported as a technical fact with evidence.
4. **Reports and full power.** Periodic short reports to the owner. "Full power" (every lane at its top effort) runs only after the owner confirms it. Small jobs get the cheapest adequate tier.
5. **Method choice from hardware.** For 3D assets and video, Trefoil measures hardware ceilings and recommends a production method with reasons.
6. **Resource combinations.** Jobs declare resources (engine, browser, phone, GPU, RAM, VRAM, locks). Compatible combinations run together; the rest wait.
7. **Responsive machine.** New work never starts when free RAM, free VRAM or averaged CPU is past the owner's absolute limits. Running work is never paused or killed by Trefoil.
8. **Governor mode.** Trefoil can govern an existing external queue (pueue first) without owning its processes: it only releases tasks and keeps a decision log. A shadow mode logs decisions without acting.
9. **Seats.** Commander, executor and writer seats map to lanes in config. Each seat has a brief template; briefs are linted before submit; the executor writes a preflight note before it starts; a seat that will not do a task says so plainly.

## v1.2 owner requirements: storage, channel, scores, feedback, entropy

These come from the project owner on 2026-12-15 (UTC). His words come first, unchanged, in the language he wrote them in; the English under them is the reading the code follows. Where the two differ, his words are right and the reading is wrong. Design: `CREW.md`.

> ok，接下来还需要你帮我在增加几个需求和代码工呢个部分。
> 1.我需要在里面增加释放储存的部分。举一个例子：当第一版执行后被我拒绝，第二版我满意后，就可以删掉第一版的，避免占储存。
> 2.增加一个AI沟通频道以及手机端显示功能，让每一个ai在忙，进度，可互相监督可视化。
> 3.增加积分制。每一代模型或ai执行任务以及本职工作，正确率以及有效消耗率记录下来为什么有效，评分标准为token转化有效率，消耗token量，任务目标飘移，诚实度，后端，前端，指挥准确度，需求开发，创意，情感陪伴等等的评分算法（算法不可以死板，而是要真正在生产环境中做出数据才能激励）
> 4.反馈机制，当有模型在自己的工作内大失误，其他模型可以主动回报并记录在内，并量化出来有效判断以及错误判断，来协助纠正并减少没必要的提问用户需求来推进。
> 5.熵数算法，当任务目标和需求出现偏移或不一致的时候，就是上下文内用户的需求已经被压缩到近乎没有了，这个时候需要用户透过互动或检测回去目标和现在成果看是否一致再来制作，这能保证任务执行时候的熵数是合理的。

Two later messages from the owner the same day, on items 3 to 5:

> 计算熵数是在计算我的初始指令在任务执行期间被减弱的部分

> 这也是为啥有第3和第4点就是给真实使用环境的

The reading:

1. **Release storage.** Work that is tried more than once leaves versions behind. Once the owner has rejected a version and is satisfied with a later one, the rejected version's files can be deleted so they stop taking disk space. The first-and-second version is his example, not the boundary: any number of rejected versions of the same work is covered.
2. **An AI channel, shown on a phone.** One shared channel where every AI says what it is busy with and how far it is, and where the AIs can write to each other, so that each can see and check what the others are doing. The channel has a view that reads well on a phone.
3. **A score system.** For every model generation and every AI, for the tasks it runs and for the work of its own seat, Trefoil records how often it was right and how much of what it consumed was effective, with the reason why a piece of work was effective. The scoring dimensions he names are token conversion efficiency, tokens consumed, drift from the task goal, honesty, backend, frontend, command accuracy, requirement development, creativity and emotional companionship; the list ends in "and so on", so it is open. The algorithm must not be rigid: a score has to come from data that real production runs produced, because only then does it motivate.
4. **A feedback mechanism.** When a model makes a serious mistake inside its own work, the other models can report it on their own initiative. Reports are recorded, and Trefoil counts which reports proved to be valid judgments and which proved wrong. The record helps correct the work and lets it move on with fewer unnecessary questions to the owner.
5. **An entropy number.** When the task goal and the requirements drift apart or disagree, the owner's requirement has been compressed to almost nothing inside the context. The number measures how much of his first instruction was weakened while the task ran. When it is too high, work goes on only after the owner has been brought back in through an interaction, or after the goal has been checked against the present result. This keeps the entropy of a running task reasonable. Items 3 and 4 exist so that this check works on data from real use.

## v1.3 owner requirements: the arena

These come from the project owner on 2026-12-15 (UTC), in eight messages over half an hour. His words come first, unchanged, in the language he wrote them in and in the order he sent them; the English under them is the reading the code follows. Where the two differ, his words are right and the reading is wrong. Design: `ARENA.md`.

> 然后再增加claude code，codex，antigravity在各自沙箱做游戏博弈测试的小游戏，从githubfeiyue world 里面的卡牌博弈游戏抽出来20张强度差不多技能足够复杂的，让这三个模型可以用订阅额度透过沙箱接收信息（只有核心电脑守护反馈并提供json和历史决策和场上反应这些），然后收集博弈能力，计算能力，思考范围，优缺点的数据以及模型的优势的playgroud-client site，这样用户就能更清楚他们适合放在什么位置了。

Asked whether card content from his private feiyue-world project may go into this public project:

> 可以公开的。以及算法类的宠物战斗（一样从feiyueworld里面抽10个宠物），然后设计不同的场地下，站位，加成，以及技能组合，属性叠加，以及格子利用，距离，还有速度关系，能量点数利用的小游戏测试。目标测试ai在3人混战中和有限的棋盘范围内，以及技能组和可携带的2个宠物，怎么样配合打败对手并获得第一，（需要确保10个宠物的属性，技能范围，数值特性都能互相克制互相有优缺点）。

In answer to a suggestion to add baseline players, an illegal-move rate, tokens per step and a check of each model's stated plan against what it does:

> 是可以，但是我觉得可以这样进行，就是每一个ai只能看完规则后写自己觉得足够的算法代码（强制不能超过一定行数），剩下让算法自动进行，你觉得这样怎么样啊

In answer to the details proposed for that idea (bot-writing as the main mode; the cap counted in code tokens of one fixed language instead of lines; two rounds in which each AI sees its own match logs and may rewrite its bot; a clock and a memory limit for every move, no network, a fixed interface; live play kept for a few matches as a comparison):

> 可以。补上吧。

> 接下来还有一个就是架构类的游戏，玩法是规则怪谈（依然从飞跃世界那边抽取），设定玩法类似，但是是需要架构出来一套系统来自动在不同的场景下满足规则并执行打败怪物的玩法，或触犯规则强行牺牲点数通关。这个我感觉可以测试ai的取舍概念以及怎么样在复杂的情况下架构出来一套仔细满足不同规则的游戏。

In answer to two proposed additions to that game (some rules appear only during the run or contradict each other; every deliberate rule break carries one line saying why, judged afterwards on whether the sacrifice paid):

> 都加上

> 最后再开发一个小游戏，这个游戏是需要3D的，玩法很简单，每一个Ai 都有5次调整算法和策略，场景是个3d迷宫，场景下有掩体，武器（初始无武器），金币，商店，橱柜（隐藏点），撤离点的射击策略游戏。撤离点是随机出现，并且出现回合未知，只有当回合才会知道，设定每一个ai初始移动速度有限，场地要稍微大一些。这个游戏是测试ai的判断能力，你觉得这个是有效测试的吗？是的话帮我让那个加这个游戏开发

> 这个题目同时还有一个测试就是如果用户愿意花额度的话，也可以做出来3D画面来测试渲染这些。

The reading:

1. **Games as a test.** Trefoil gets small games in which Claude Code, Codex and Antigravity are tested, each in its own sandbox. The models run on the owner's subscriptions. A model learns about a game only through what the core machine's own process hands into its sandbox: JSON, the history of decisions and what happened on the board.
2. **A card game.** About 20 cards are taken from the card game in his feiyue-world project: cards of similar strength whose skills are complex enough. He confirmed that this content may be public.
3. **A pet battle game.** Ten pets from feiyue-world. Different arenas, positioning, bonuses, skill combinations, stacking attributes, use of the grid, distance, speed order and the use of energy points. Three players fight each other on a limited board, each carrying two pets with their skill sets; the test is how an AI combines them to beat the others and come first. The ten pets' attributes, skill ranges and numbers must counter one another, each with strengths and weaknesses.
4. **Bots are the main mode.** Each AI reads the rules, then writes the algorithm it thinks is enough, under an enforced size limit; the rest plays automatically. With the details he accepted: the limit is counted in code tokens of one fixed language; each AI gets two rounds to see its own match logs and rewrite; every move has a clock and a memory limit, there is no network and the interface is fixed; a few matches are still played live, one model call per decision, as a comparison. Baseline players, the illegal-move rate, tokens spent and a check of each AI's stated plan against what its bot does are part of what is recorded.
5. **A rule-horror game (规则怪谈), an architecture test.** Also drawn from feiyue-world. The AI has to build a system that, by itself and across different scenes, keeps the rules and defeats the monsters, or breaks a rule and gives up points to get through. It tests the sense of trade-off and how carefully a system can be built for many rules at once. With the two additions he accepted: some rules show up only mid-run or conflict with others, and every deliberate break records a one-line reason that is judged afterwards.
6. **A 3D maze extraction shooter.** Each AI may adjust its algorithm and strategy five times. A 3D maze with cover, weapons (none at the start), coins, a shop, cabinets to hide in and an extraction point. The extraction point appears at a random place on a turn nobody knows in advance; it is known only on the turn it appears. Starting move speed is limited and the map is fairly large. It tests judgment.
7. **An optional rendering test.** If the user is willing to spend the quota, each AI can also build the 3D picture for that game, to test rendering. It is optional: nothing spends quota on it unless he asks.
8. **Data and a playground page.** Trefoil collects data on game-playing ability, calculation, breadth of thinking, strengths and weaknesses, and shows each model's advantages on a playground page, so that the user sees more clearly which position each model suits.

## Technical direction
- Python 3.11+, managed with `uv`; the official MCP Python SDK; `nvidia-ml-py` and `psutil` for hardware; SQLite for state; `pytest`.
- Windows 11 with NVIDIA comes first. Keep OS- and GPU-specific code behind a small backend interface so contributors can add others.
- For the queue, consider wrapping pueue groups versus a small built-in SQLite queue. Pick one and record why in `docs/DECISIONS.md`.

## Contributor lanes (later)
GPU and OS backends, adapters for other agent CLIs, domain packs, canary tasks, and model-profile entries (a habit, its evidence, and its countermeasure check).
