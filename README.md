<div align="center">
  <img src="desktop/design/taskmind-mark.svg" width="48" height="48" alt="">
  <h1>TaskMind</h1>
  <p><strong>支持断点续接与交付核验的本地 AI Agent 工作区</strong></p>
  <p>
    <a href="https://github.com/Tassel9/TaskMind/stargazers"><img src="https://img.shields.io/github/stars/Tassel9/TaskMind?style=flat-square&amp;color=383838&amp;labelColor=606060" alt="GitHub Stars"></a>
    <img src="https://img.shields.io/badge/Python-3.12%2B-383838?style=flat-square&amp;labelColor=606060" alt="Python 3.12+">
    <img src="https://img.shields.io/badge/Windows-Desktop_%2B_CLI-383838?style=flat-square&amp;labelColor=606060" alt="Windows 桌面端和 CLI">
    <img src="https://img.shields.io/badge/Extensions-MCP_%2B_Skills-383838?style=flat-square&amp;labelColor=606060" alt="MCP 和 Skills">
  </p>
  <p>
    <a href="#项目亮点">项目亮点</a> ·
    <a href="#快速开始">快速开始</a> ·
    <a href="#第一个任务">第一个任务</a> ·
    <a href="#运行机制">运行机制</a> ·
    <a href="#评测结果">评测结果</a> ·
    <a href="#开发与测试">开发与测试</a>
  </p>
</div>

TaskMind 是运行在 Windows 上的本地 Agent Harness。你可以用桌面端或命令行交代任务，查看每一步调用了什么工具，决定哪些操作可以执行。中断后，从检查点继续。交付文件时，可以回读内容、重算表格合计，并核对发布副本。
正在计划升级成**Personal Agent**

## 项目亮点

- 实现**工具结果高低水位控制与分层压缩**，根据运行余量保留完整读取结果，超过高水位后按低水位精简旧回执。在 DeepSeek V4.1 Flash 1214 的 [60 道合成读取任务](docs/context-budget.md)中，相比固定小额度，固定高低水位策略使按序读取并答对的任务从 **31/60 增至 58/60**，模型费用估算降低 **32.11%**。
- 用 **Post-Run Reflection** 从用户原话提取带证据的事实，按字段做版本校验，通过 **SQLite WAL** 事务合并多 Agent 提案。启用[融合记忆](docs/memory-fusion.md)后，8 路并发写入不同字段的首次保留数从 **10/80 提升至 80/80**，减少了冲突重试。[对照实验](docs/memory-fusion-evaluation.md)
- 设计 **Run–Task–Checkpoint 断点恢复机制**，跨 Run 跟踪任务进度，通过 SQLite 事务去重并发恢复请求，按操作回执核对未决写入。[故障注入测试](https://github.com/Tassel9/TaskMind/issues/2)中，文件写入和发布分别在生效后被强制中断，恢复后各操作累计只执行 **1 次**。
- 搭建**动态 Harness**，从执行轨迹识别重复读取、无关工具加载和交付偏差，生成候选策略并进行配对评测与独立复核。在 [6 份合成台账](#长文件中保留用户点名的记录)上，保留目标行使整文件回读从 **12 次降至 0 次**，两组均答对 **12/12**，模型总 Token 减少 **74.42%**。
- 通过 **Agent-as-Tool** 委派独立子会话，结合 **Durable Inbox**、租约与 **Fencing Token** 恢复中断的后台作业并拒绝旧执行代次的迟到结果。模拟收信后进程退出，重启后正确采用更正的任务从 **0/6 提升至 6/6**。[子 Agent 通信与实测](docs/subagent-communication.md)

## 工作区预览

![TaskMind 工作区，左侧是置顶和最近会话，中央输入区提供普通与规划模式](docs/images/taskmind-workspace.png)

打开工作区即可输入任务。选择「普通」直接执行，或选「规划」先做只读调查。点击「汇总表格」「排查日志」「整理文件」可以填入示例，再按需修改。本文的桌面端截图均使用合成数据。

<details>
<summary><strong>中断后，怎样知道接下来该做什么？</strong></summary>

下面的订单接口排查已完成日志定位和配置核对，还剩回归用例和交接报告。展开进度可查看步骤，点击「从断点继续」会创建一次新的执行，并保留之前的记录。

![订单接口排查完成四步中的两步，左侧选中已中断的会话，右侧展开执行过程](docs/images/taskmind-workspace-recovery.png)

需要临时离开时，点输入框右下角的「暂停」保留断点。「更多运行操作」中的「取消运行」会在二次确认后结束本次执行。

</details>

<details>
<summary><strong>查看上下文预算和跨会话记忆</strong></summary>

在会话右上角打开「执行详情」，切换到「上下文」，按模型步骤查看输入构成和摘要记录。压缩作用于发给模型的内容，原始会话历史保留在本机。

![第四步请求的上下文预算与输入构成](docs/images/taskmind-workspace-context.png)

「更多工具 → 长期记忆」分别显示每次带入的核心偏好和按任务召回的普通记忆。展开条目可查看正文、读取次数和修订记录。

![长期记忆中的核心偏好、普通记忆和展开的正文](docs/images/taskmind-workspace-memory.png)

</details>

## 快速开始

准备 Windows、Python 3.12 或 3.13 和一个可用的模型 API。桌面端还需要 Node.js 22 和 npm。以下命令使用 PowerShell，从仓库根目录开始。

### 1. 安装后端并配置模型

```powershell
Set-Location backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m app --setup
```

选择 DeepSeek、Qwen、OpenAI 或 Anthropic，确认模型名称和 API 地址后输入密钥。向导把密钥保存到 Windows 凭据管理器。以 DeepSeek 为例，默认模型为 `deepseek-flash`。

看到「现在进入 TaskMind？」时，使用桌面端请选 `n`，继续下一步。使用 CLI 请按回车，直接开始对话。

<details>
<summary>已有环境变量或希望使用 backend/.env</summary>

可以跳过 `--setup`，按 [配置示例](backend/.env.example) 在 `backend/.env` 中填写模型配置。以 DeepSeek 为例，替换下方密钥即可。

```ini
MODEL_DEFAULT_PROVIDER=deepseek
DEEPSEEK_API_KEY=你的密钥
DEEPSEEK_MODEL=deepseek-flash
DEEPSEEK_BASE_URL=https://api.deepseek.com
```

OpenAI 适配器默认使用 Responses API。接入只支持 Chat Completions 的端点时，设置 `OPENAI_API_STYLE=chat_completions`。完整字段见 [模型配置](backend/app/models/config.py)。

启动时优先使用已保存的模型设置和对应的 Windows 凭据，进程环境变量优先于 `.env`。桌面端可在「设置 → 模型」保存后选择「重启并应用」。

</details>

### 2. 启动桌面端

在刚才的 `backend` 终端启动本地服务并保持运行。

```powershell
.\.venv\Scripts\python.exe -m app.server --port 8000
```

在仓库根目录打开第二个 PowerShell 窗口，检查服务并启动 Electron。

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
Set-Location desktop
npm ci
npm run electron:dev
```

健康检查应返回 `status=ok` 和当前模型信息。桌面端通过 `ws://127.0.0.1:8000/rpc` 接收事件。更换端口时，在启动桌面端前同步设置 `$env:VITE_AGENT_SERVER_URL`，例如 `'http://127.0.0.1:8001'`。

### 或使用 CLI

CLI 在进程内启动同一套运行时，可以独立使用。在 `backend` 目录运行以下命令。

```powershell
.\.venv\Scripts\python.exe -m app
```

输入 `/new` 新建会话，`/sessions` 查看历史，`/runs` 查看执行记录。用 `/checkpoints` 找到检查点，`/run recover <Run ID>` 恢复中断的执行，`/trace <Run ID>` 查看轨迹。完整命令见 `/help`。

## 第一个任务

用一张销售表验证从读取到交付的全过程。在仓库根目录找到 `workspace/` 文件夹，若不存在就先创建。在其中新建 UTF-8 文件 `sales.csv`，确保同目录下尚无 `report.md`。

```csv
amount
10
20
```

在桌面端点「新建任务」，保持「普通」模式。点击「汇总表格」填入下面的示例，按 Enter 发送。

> 请汇总 sales.csv 的 amount 列，按“合计=整数”格式在根目录新建 report.md，并发布该文件。

1. 在「确认交付要求」中核对输入文件、`amount` 列、输出文件和发布要求，选择「重算 CSV 单列整数合计」。
2. 点击「授权读取并发送」。TaskMind 记录输入版本，模型通过文件工具读取数据并生成报告。
3. 在 `report.md` 卡片中查看核验明细。正确的 `workspace/report.md` 应只有一行 `合计=30`。各项检查通过后，点击「下载已核实副本」。

![销售汇总报告的输入版本、输出文件、整数合计、发布检查和下载入口](docs/images/taskmind-delivery.png)

<details>
<summary>发送前如何确认读取范围和发布要求？</summary>

![确认交付要求，授权读取 sales.csv 的 amount 列，指定 report.md 和发布条件](docs/images/taskmind-review.png)

可以在这里修改输入路径、列名和发布选项。点击「返回编辑」会保留任务原文。首次确认发送后才会创建会话。

</details>

这里的「发布」会在本机保存一份托管副本。若运行期间输入文件发生变化，合计会标为「待核实」。若用户明确要求「不发布」，系统会阻止创建发布副本。[查看核验规则和 RPC 示例](docs/runtime-verification.md)

## 运行机制

桌面端和 CLI 共用 [ConversationService](backend/app/conversation/service.py) 与 [RunManager](backend/app/run/manager.py)。默认由一个 [AgentLoop](backend/app/agent/loop.py) 组织模型请求和工具调用。

```mermaid
flowchart LR
    UI["Electron + React"] <-->|WebSocket /rpc| Host["FastAPI Host"]
    Host <--> Service["会话与运行管理"]
    CLI["CLI"] <--> Service
    Service --> Loop["AgentLoop"]
    Loop <-->|按预算组装上下文| Model["模型 API"]
    Loop <-->|权限检查与审批| Tools["文件 · Shell · MCP · 电脑"]
    Loop --> Store["检查点与操作回执"]
    Store --> Verify["交付核验"]
    Verify --> Service
```

| 任务阶段 | TaskMind 如何处理 |
| --- | --- |
| 制定计划 | 普通模式直接执行。规划模式先做只读调查，生成待确认的计划。Task 保存目标与步骤，一项任务可跨多次运行（Run）。 |
| 执行工具 | 按权限决定是否请求审批。Windows 受限 Shell 和隔离模式的本地 stdio MCP 使用 AppContainer 与 Job Object。显式信任的宿主模式使用当前用户权限。[沙箱范围与 MCP 配置](docs/sandbox.md) |
| 整理上下文 | 优先精简旧工具输出，再将早期对话整理为滚动摘要。公共前缀稳定时可推迟压缩。主模型、摘要和恢复后的调用共用执行链预算。[用量口径](docs/run-budget.md) |
| 暂停与恢复 | 模型请求前、工具调用前后保存检查点。恢复会创建后继 Run，同一断点的并发恢复请求在 SQLite 事务中去重。对已发出但缺少回执的操作先查证结果，外部写入还需依赖目标系统的幂等键或可查询记录。 |
| 核对结果 | `completed` 表示执行结束。对已声明的交付条件，`verification` 单独给出已满足、未满足或待核实的结论。文件可核对版本、指定文本或 CSV 整数合计，桌面输入可回读目标控件。[核验与恢复](docs/runtime-verification.md) |

### 子 Agent 委派和通信

启动后端前设置 `TASKMIND_SUBAGENTS=1`，即可使用同步委派、后台执行、追问、收信和停止等工具。该功能默认关闭。父 Agent 可以为单次作业指定 `deliver_to`，在同一事务中提交结果并投递给同级子会话。新消息可排队等待下次任务，也可在当前结果提交前触发重算。

子 Agent 只能处理获准提供的材料。即使同时启用融合记忆，子 Agent 也没有直接写库权限。宿主需要校验来源和版本后才能提交候选事实。[七个工具与执行边界](docs/subagent-communication.md) · [记忆提交协议](docs/memory-fusion.md)

### 记忆与技能

**记忆保存长期信息。** 核心记忆随请求带入，普通记忆每次运行召回一次，默认最多选取 5 条候选，正文按需读取。配置向量服务后，系统用 RRF 融合 SQLite FTS5 和向量检索结果。向量服务不可用时使用全文检索。记忆作为历史背景，工具授权以当前请求和权限规则为准。

**工作区融合记忆（可选）。** 启动后端前设置 `TASKMIND_FUSION_MEMORY=1`。自动整理按主题、属性和原文证据保存事实，同值合并来源，冲突值等确认后再使用。撤回来源时重新检查剩余证据。旧记忆仍可读取，开关默认关闭。[实现与切换说明](docs/memory-fusion.md)

**技能保存可复用的做法。** TaskMind 从已完成的任务中提炼候选技能，经过人工审核后发布。在 CLI 用 `/skill-candidates` 查看候选，或在桌面端「设置 → 扩展能力」管理已安装技能与 MCP 服务。

<details>
<summary>手写一个 SKILL.md</summary>

将下面的内容保存到 `backend/.taskmind/skills/check-report/SKILL.md`。`name` 必须和目录同名，`description` 用来说明何时使用该技能。

```markdown
---
name: check-report
description: 用户要求核对销售汇总报告时，逐项检查输入版本、求和列和输出格式。
---

先确认用户授权读取的输入文件和列名，再核对报告中的合计。
列名重复或输入版本变化时，说明需要用户复核的原因。
```

项目级 `backend/.taskmind/skills/` 中的同名技能优先于用户级 `~/.taskmind/skills/`。下次运行时，TaskMind 会重新扫描目录，模型根据描述调用 `skill_read` 读取正文。[格式校验](backend/app/skills/parser.py) · [发现顺序](backend/app/skills/discovery.py)

</details>

## 评测结果

### 记忆整理和跨会话召回

在 31 道无撤回的合成任务中，旧反思和新整理各调用了 91 次 DeepSeek V4.1 Flash 1214。整理阶段的输入与输出合计从 91,500 降至 48,818 Token，减少 **46.6%**。34 题回归中，旧反思答对 30 题，新整理加本地检索答对 31 题。其中 8 道独立交接题复测分别答对 7 题和 5 题。项目改名和跨主题依赖仍需核对原文。

[实验方法与失败样例](docs/memory-fusion-evaluation.md) · [逐题 CSV](docs/memory-fusion-1214.csv) · [统计与审计记录](docs/memory-fusion-audit.json)

### 工具结果预算怎么选

连续读取文件时，过早裁剪旧回执可能让模型丢失后续选路需要的标记，导致重复读取。固定高低水位策略在运行余量充足时保留最多 17,280 Token 的完整结果，超过高水位后按 10,080 Token 精简旧回执。动态策略还会根据当前请求的剩余空间决定能否扩额。

在 60 道独立合成题上，固定高低水位和动态分配均通过 58 道。两组在相同读取轨迹上的裁剪决策一致，动态组估算费用高 0.93%。连续读取场景可在启动后端前设置 `CONTEXT_BUDGET_MODE=watermark` 试用。默认值为 `base`。详见[策略与实验说明](docs/context-budget.md)和[逐题数据](docs/context-budget-1214.csv)。

### 长上下文中的前缀复用

2026-12-27 使用官方 `deepseek-flash`（[当日版本 V4.1 Flash 1214](https://api-docs.deepseek.com/zh-cn/news/news261214/)）测试 4 组合成长历史任务。每组从早期对话找出验收批号，再依次读取 4 份文件，各取一个编码。使用默认上下文阈值，按组交替运行两种策略。所有任务均在第二次主模型请求前越过 51,200 Token 软线。

| 指标 | 到软线立即摘要 | 前缀稳定时延后摘要 |
| --- | ---: | ---: |
| 文件顺序正确且 5 个编号按序匹配 | 4/4 | 4/4 |
| 严格通过，含输出格式 | 3/4 | 4/4 |
| 首轮后主模型命中输入 / 总输入 | 355,968 / 491,377 | 677,888 / 699,474 |
| 首轮后输入缓存命中率 | 72.44% | 96.91% |
| 全程命中输入 / 未命中输入 / 输出 Token | 358,016 / 350,063 / 2,341 | 679,936 / 180,916 / 1,450 |
| 主模型与摘要调用合计 | 24 | 20 |
| 单次任务耗时中位数 | 6.50 秒 | 5.29 秒 |

延后摘要使全程总 Token 增加 21.38%，未命中输入减少 169,147 Token。按[当日官方空闲时段价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)计算，命中输入、未命中输入、输出每百万 Token 分别为 0.02、1、4 元。四组模型费用合计估算从 0.3666 元降至 0.2003 元，降低 45.36%。上述数据包含全部运行，适用范围为这组跨越软线的顺序读取任务。

### 五项上下文优化的组合回归

2026-12-27 在同一官方 Flash 1214 接口上，用 `5f9e4db` 对比开启[三项可选策略](docs/adaptive-harness.md#上下文准备与压缩时机)的完整实现。两组都已具备上节的稳定前缀延后摘要机制。17 对合成任务覆盖 16 份输入，其中一份用两种工具预算测试。各组交替先运行，按实际请求汇总主模型和摘要用量，计入失败任务。

| 指标 | 原版 | 完整实现 |
| --- | ---: | ---: |
| 按要求读取且答案正确 | 16/17 | 16/17 |
| 主模型与摘要调用合计 | 60 | 53 |
| 首轮后主模型缓存命中率，按输入 Token 加权 | 62.49% | 68.56% |
| 命中输入 / 未命中输入 / 输出 Token | 205,440 / 296,613 / 4,311 | 199,040 / 255,672 / 3,725 |
| 总 Token | 506,364 | 458,437 |
| 按空闲时段价格估算的费用 | 0.3180 元 | 0.2746 元 |
| 单次任务端到端耗时中位数 | 2.16 秒 | 2.32 秒 |

本组总 Token 降低 **9.46%**，费用降低 **13.65%**。节省主要来自连续读取八份文件的任务。两组都未通过同一道题，原版重复读取并耗尽步数，完整实现按序读取后漏报一个编码。单看双方都通过的 16 对，费用降低 **2.22%**。两道文件中部查行题的总 Token 减少 **33.32%**，未命中输入却增加 **72.32%**，费用增加 **53.87%**。因此前缀观测与请求内计数复用默认生效，按行预览、批量精简和价格策略保留独立开关。

### 长文件中保留用户点名的记录

旧的工具输出被压缩时，头尾预览可能丢掉文件中部的目标行。候选策略 `record_preview_v1` 在原有预算内保留唯一匹配的整行。用 DeepSeek V4.1 Flash 1214 对 6 份合成台账做配对测试，每份每组运行两次，两组都能回读原文件。

| 指标 | 默认策略 | 保留目标行 |
| --- | ---: | ---: |
| 有证据支持的正确回答 | 12/12 | 12/12 |
| 首次请求能看到目标行 | 0/12 | 12/12 |
| 整文件回读次数 | 12 | 0 |
| 模型请求次数 | 24 | 12 |
| 模型总 Token | 170,247 | 43,557 |

两组均答对全部问题。在这组任务里，省去整文件回读使模型总 Token **减少 74.42%**。[配对记录](https://github.com/Tassel9/TaskMind/issues/12) · [验收代码](backend/tests/eval/axis_context.py)

### 子 Agent 直连与父级转发

在 12 份版本化接口契约上，由 DeepSeek V4.1 Flash 1214 父模型实际调用工具。四组均通过 12/12。耗时包括父模型编排、子任务执行和最终答复。总 Token 统计所有父子请求的输入和输出。

| 接收会话 | 父模型转发 P50 | 子 Agent 直连 P50 | 直连总 Token 变化 |
| --- | ---: | ---: | ---: |
| 由宿主预先准备 | 3,678 ms | 3,469 ms | −7.1% |
| 由父模型临时创建 | 3,570 ms | 3,955 ms | +19.5% |

已有接收会话时，直连减少了父模型复述，P50 降低 **5.7%**。一次性任务可直接在第二次委派中转发。临时为直连创建接收会话会多一次父模型调用，P50 增加 **10.8%**。[对照方法与故障注入](docs/subagent-communication.md) · [逐题 CSV](docs/subagent-1214.csv)

### 子 Agent 并发预算与只读隔离

**并发预算。** 在[离线回归](backend/tests/offline/run/test_shared_budget.py)中，父任务先调用一次模型，再由 3 个子 Agent 并发申请额度。执行链总上限分别为 2、3、4 次时，获准调用的子 Agent 分别为 0、1、2 个，父任务均保留最后一次调用。取消后，迟到的模型回执计入原运行，其中的工具调用不会执行。

**双来源查证。** 宿主绑定两份授权材料，两个只读子 Agent 串行查证，各自只接收问题和一份快照，工具集为空。宿主校验行号并从原文回填引用，父任务比对结论。用 DeepSeek V4.1 Flash 1214 对 6 个合成任务做配对测试，每个任务每组运行两遍。与父任务直接查证相比，引用、数值与关系均正确的次数从 **8/12 提升至 11/12**，父端单次输入峰值的中位数从 3,201 降至 661.5 Token。整链请求从 24 次增至 48 次，耗时中位数从 1,239 ms 增至 2,418 ms。[双来源配对记录](https://github.com/Tassel9/TaskMind/issues/14)

保留目标行、工具选择、双来源查证和 CSV 交付等自适应策略默认关闭。[启用、复测与回退](docs/adaptive-harness.md)

### 历史评测

[V4 Pro 前缀复用专项](backend/tests/eval_legacy/reports/prefix_cache_ab/20260930_v4pro_3pairs/report.md)使用 12,000 Token 软线，已归档。早期 V4 Flash 综合回归按样本平均的缓存命中率分别为 [68.0%](backend/tests/eval_legacy/reports/comprehensive/20260823_091702_628798/report.md) 和 [75.5%](backend/tests/eval_legacy/reports/comprehensive/20260823_112858_055392/report.md)。各批次独立统计。

以下两批 Eval V1 使用当时的 `deepseek-v4-flash`，各自的版本、场景和逐次结果保存在报告中。

| 测试范围 | 结果 | 原始报告 |
| --- | --- | --- |
| 综合回归，68 个场景各运行 3 次 | 192/204 次通过（94.1%），57/68 个场景连续 3 次通过（83.8%） | [2026-08-23](backend/tests/eval_legacy/reports/comprehensive/20260823_112858_055392/report.md) |
| 关闭前缀复用的对照批次，取其中 12 个技能学习场景 | 33/36 次通过（91.7%） | [2026-09-29](backend/tests/eval_legacy/reports/comprehensive/20260929_no_prefix_reuse_3runs/report.md) |

## 开发与测试

| 位置 | 用途 |
| --- | --- |
| [backend/app](backend/app/) | Python 运行时、模型适配器、工具、任务和本地服务 |
| [desktop/src](desktop/src/) · [desktop/electron](desktop/electron/) | React 界面、RPC 客户端、Electron 主窗口与独立审批浮窗 |
| `workspace/` | 默认文件工作区，工具使用相对路径 |
| `backend/.taskmind/` | `taskmind.db` 保存会话、运行和检查点。`tasks/` 保存任务 JSON，`memory/` 保存记忆，`artifacts/` 保存本地发布副本 |

模型请求会把选入上下文的内容发送到配置的模型端点。向量服务、网络搜索及联网工具也会按各自配置访问外部服务。本机数据和密钥配置已列入 Git 忽略规则。

在已安装依赖的仓库根目录运行以下离线检查。后端示例覆盖上面的 CSV 任务，包括错误合计、版本变化和禁止发布。

```powershell
Push-Location backend
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q tests/offline/verification/test_csv_sum.py
Pop-Location

Push-Location desktop
npm test
npm run build
Pop-Location
```

`npm run build` 包含桌面端类型检查、Vite 构建和 Electron 主进程编译。查看[界面说明与验收记录](desktop/REDESIGN.md)或[桌面端重构 Issue](https://github.com/Tassel9/TaskMind/issues/16)。

完整后端测试在 `backend` 目录执行 `.\.venv\Scripts\python.exe -m pytest`。Windows 下部分 Skill 测试需要创建符号链接的权限。真实模型评测需单独运行，会产生 API 费用。

[后端测试与实测指南](backend/tests/README.md) · [记忆并发测试](backend/tests/offline/memory/test_memory_concurrency.py) · [CI 配置](.github/workflows/ci.yml)
