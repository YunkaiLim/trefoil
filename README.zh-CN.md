# Trefoil

[English](README.md)

> **5道测试是面试题，量化积分是培训，工作责任是员工制。**
>
> 这是项目主人定的总纲（原话）。之所以站得住：每条 lane 拿到的都是主人的原始指令，任何一条 lane 都可以举报别的 lane 越权或出错，积分账本把被举报的、被细化的、被补上的遗漏都记成可以量化的单位。详见[竞技场说明](docs/ARENA.md)和[需求文档](docs/REQUIREMENTS.md)（英文）。

Trefoil 在一台电脑上为多个 AI 编程命令行工具排队执行 Markdown 任务。本地 worker 先检查资源上限，每个任务只交给一条 lane 运行，并把各项独立证据检查的结果记录到 SQLite。项目还包含交接包（handoff packet）、项目地图、规则文件检查器、对话记录挖掘、MCP 工具，以及基于模拟的 canary 测试。

**当前状态**：队列和命令行已在 Windows 上用本地测试 adapter 跑通。各厂商 CLI 的真实参数、权限设置和用量上报，仍需对照你安装的版本逐一核实。已测试的路径和尚未解决的问题见[交接文档](docs/STATUS.md)（英文）。

本页之外的文档目前只有英文版。

## 跑通第一张任务卡

在源码目录中开始，并确保 [uv](https://docs.astral.sh/uv/) 在 PATH 上。Trefoil 需要 Python 3.11 或更高版本。运行 `uv sync --locked`，把项目和锁定的依赖装进本地环境。有 Git 才能使用 diff 检查和项目地图的历史记录。这个例子不需要 GPU，也不需要任何厂商账号。

新建一个名为 `first-project` 的文件夹。例子使用内置的 fake adapter，不会启动任何厂商进程。检查项只验证任务卡本身是否存在，所以这一步只走通队列和证据流程，不消耗任何额度。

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

输出中应出现 `Finished: 1 done` 和 `all 1 checks passed`。提交时，任务卡路径相对于你运行命令的目录；证据路径则在项目内解析。如果队列全部被挂起、没有启动任何任务，命令以退出码 3 结束，可以用 `status` 查看原因，或用 `run --watch` 等待。状态、日志和提示词都保存在 `.trefoil/` 下，该目录会自带忽略文件，请只留在本地。任务卡请用 UTF-8 编码，TOML 文件请用不带 BOM 的 UTF-8。

## 运行你自己的任务

各厂商的 CLI 需要另行安装并登录。先用 `doctor` 检查，再把 demo lane 换成真实的 lane，并为项目写上合适的目标和证据检查。运行前请先审阅命令和任务卡：检查命令会以你的权限在本机执行。无界面运行的 Claude 可能需要设置权限模式，请按工作内容选择。下面的例子只请求做规划。

```toml
[lanes.claude]
permission_mode = "plan"
requires_approval = true
max_parallel = 1

[lanes.codex]
sandbox = "workspace-write"
cooldown_minutes = 15
```

`approve ID` 放行一个等待审批的任务，`cancel ID` 取消任务，`retry ID` 把失败、已取消或需要返工的任务重新排队。在可运行的任务中，整数 `priority` 越大越先运行。lane 设置 `enabled = false` 后不再派发任务。command 覆盖项指定可执行文件和基础参数。模型、沙箱和权限模式设在 lane 上，max_turns 设在任务卡上，其他参数放进 lane 的 extra_args 数组。

额度窗口的 `budget_minutes` 是你自己设定的时间节流，它无法告诉你订阅还剩多少余额。额度耗尽的提示会让 lane 暂停，直到窗口重置或冷却结束。CPU 和内存阈值对所有任务生效；GPU 检查只针对 gpu-heavy 任务以及显存估算大于零的资源类别。gpu-heavy 默认预留 1024 MiB，请按你的工作负载调整。

[设计与配置](docs/DESIGN.md) · [需求](docs/REQUIREMENTS.md) · [MIT 许可证](LICENSE)

## 管控现有的 pueue 队列

在 governor 模式下，Trefoil 决定一个正在运行的 [pueue](https://github.com/Nukesor/pueue) 队列里的任务何时可以启动，但不接管这些进程。它读取 `pueue status --json`，用 `pueue enqueue` 或 `pueue start` 放行任务，从不暂停、终止或重启任务。把要管控的队列分组映射到 lane，然后先用影子模式（shadow）运行：它记录每一个决定，但什么也不放行。`uv run trefoil --project DIR init --governor` 会根据你的队列分组、硬件和找到的 agent CLI 生成一份起步配置，[governor 快速上手](docs/QUICKSTART-governor.md)（英文）会一步步带你走完。手写的话，配置的核心是：

```toml
[lanes.codex]
max_parallel = 2              # lane 的上限；运行模式会把分组的 parallel 设成这个值

[governor.groups]
agents = "codex"              # pueue 分组 -> lane

[hardware.thresholds]
ram_free_mb_min = 8192        # 绝对上限：空闲内存低于 8 GB 时不启动新任务
cpu_percent = 0
cpu_avg_percent_max = 85      # 取多次读数的平均值
```

```sh
uv run trefoil gov shadow --once          # 哪些任务会被放行、挂起或跳过，以及原因
uv run trefoil gov explain 12             # 单个任务：画像、effort、守卫规则、决定
uv run trefoil gov status                 # 每个任务的最近一次决定
uv run trefoil gov run --interval 30      # 真正放行，每 30 秒一轮
uv run trefoil report                     # 已完成、挂起、失败、空闲的 lane 和剩余额度
```

任务文件夹来自命令行（默认是 `--task-dir DIR`）。文件夹里的任务说明（`TASK.md`）、`EFFORT.txt` 和 `RESOURCES.txt` 写明任务需要什么。新任务应以 stashed 状态加入（`pueue add --stashed`），这样队列启动的任务永远不会多于 governor 放行的数量。没有 `EFFORT.txt` 的任务由规划器给出档位并附上理由；运行模式会在放行前把它写进 `EFFORT.txt`。内置守卫规则同样适用于被管控的任务，例如没有时间盒（time box）的任务说明会被跳过，直到补上为止。第一次执行 `gov run` 之前，请先读 [governor 设计文档](docs/GOVERNOR.md)和[带注释的示例配置](docs/examples/governor.toml)。

## 检查规则文件夹

在 trefoil.toml 中加入下面的配置，替换默认的文件列表。

```toml
[hygiene]
files = ["AGENTS.md", "rules/**/*.md"]
check_guards = true
```

运行 `uv run trefoil --project first-project hygiene check`，得到一份报告和建议的修改 diff。开启 check_guards 后，守卫或 hook 说明里引用的本地文件如果不存在，会得到“规则未被执行”（unenforced-rule）的警告。这只检查文件是否存在，无法确认已安装的 hook 是否真的在运行。

## 看每条 lane 怎么玩游戏

竞技场（arena）是五个小游戏：卡牌对决、三人宠物混战、守规则的十层空楼、迷宫撤离，还有纸面股票市场（单人版，以及三个账户同场、带庄家位的版本）。每条 lane 读完规则后，在大小上限内写一个 Python 小算法；之后算法在固定种子上互相对战，不再调用模型，报告会给出得分、失误、打法习惯，以及每条 lane 说的打法和它的算法实际做的是否一致。这些测试没有赢家：页面开头给的是每条 lane 适合的位置（指挥、执行，或者只写汇报、不做审核）。股票市场只是纸面模拟：不连券商、不碰真钱，仓库里也不放任何行情数据。会调用模型的命令都会先问一句。

```
uv run trefoil --project first-project arena games
uv run trefoil --project first-project arena write --game duel --lane claude
uv run trefoil --project first-project arena play --game duel
uv run trefoil --project first-project arena report --game duel
```

它测的是推理和按规格写代码，不是长时间的编码任务。请先读[竞技场说明](docs/ARENA.md)：里面有给没有无界面 CLI 的工具用的手动路线、改算法的轮次，以及算法沙箱的限制。

## 每天压缩三家的会话记录

Claude Code、Codex 和 Antigravity 会把每一次会话都存在硬盘上。`trefoil sessions` 把已经安静下来的会话压缩进一个归档，每一份都逐字节核对过。默认完全不动这几个工具自己的文件；在 `[sessions]` 里设 `mode = "move"` 才会删掉原文件来腾出空间，`trefoil sessions restore` 可以把任何一份原样放回去。

```
uv run trefoil --project first-project sessions plan       # 只列出会做什么，不改任何东西
uv run trefoil --project first-project sessions compact
uv run trefoil --project first-project sessions schedule   # 打印这台电脑每天定时运行要用的那一行
```

各家记录存在哪、每种模式会怎样处理原文件、怎样恢复，见 [说明](docs/SESSIONS.md)（英文）。
