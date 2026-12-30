<div align="center">
  <h2>TaskMind 个人智能助理</h2>

  <p>
    <a href="https://github.com/Tassel9/TaskMind/stargazers"><img src="https://img.shields.io/github/stars/Tassel9/TaskMind?style=flat-square" alt="GitHub Stars"></a>
    <img src="https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square" alt="Python 3.12">
    <img src="https://img.shields.io/badge/FastAPI-0.141.1-009688?style=flat-square" alt="FastAPI 0.141.1">
    <img src="https://img.shields.io/badge/React-18-61DAFB?style=flat-square" alt="React 18">
    <img src="https://img.shields.io/badge/LLM-DeepSeek-4D6BFE?style=flat-square" alt="DeepSeek">
    <img src="https://img.shields.io/badge/Agent-Harness-20232A?style=flat-square" alt="Agent Harness">
  </p>

  <p>运行在 Windows 上的 <strong>Personal Agent</strong>，支持桌面端和命令行。</p>
  <p>TaskMind 记住你的工作偏好，按约定时间执行任务，支持中断后继续，并在交付前回读文件、核对结果。</p>
</div>

## 项目解决什么问题

每周汇总销售表时，报告格式往往固定，原始数据却一直在变。程序中途退出，接手的人要先确认报告是否已经写入。原表临时补了一笔销售额，还得查清报告用的是哪一版数据。

TaskMind 可以记住固定的做法，也能逐次核对交付结果。

- 在会话里说明目标和交付条件，常用的报告格式可以保存为偏好。
- 直接开始工作，或先查看只读调查生成的计划，再决定是否执行。
- 为重复任务安排时间，到点后在原会话中查看本次执行记录。
- 中断后查看已经完成的步骤和操作回执，从可用的检查点继续。
- 在桌面端确认输入文件和求和列，让 TaskMind 独立重算整数合计，核对输入版本、输出文件和本机发布副本。

当前版本支持工作区文件处理、日志排查、定时任务和桌面操作。在「设置 → 连接」中，可以为指定文件或 Gmail 来信[设置条件提醒](docs/personal-agent.md#设置一次条件提醒)，也可以[约定多次核对](docs/personal-agent.md#设置持续委托)。查到文件非空或已有对应回复，后续核对就会停止。

## 项目预览

**从工作区发起任务**

![TaskMind 普通对话中输入销售表任务](docs/images/taskmind-workspace.png)

在「新建任务」中直接输入要求。这里用一份合成的 `sales.csv` 汇总 `amount` 列，生成 `report.md`。[准备示例文件并发送请求](#第一个任务)。

**确认读取范围与交付要求**

![确认交付要求，指定输入文件、求和列、输出路径和发布条件](docs/images/taskmind-review.png)

发送前可以修改输入文件、列名和输出路径。选择「重算 CSV 单列整数合计」并授权读取后，TaskMind 会记录这次任务使用的输入版本。

**核对报告并下载副本**

![报告的输入版本、输出文件、整数合计和发布副本均已核实](docs/images/taskmind-delivery.png)

示例中两笔销售额分别为 10 和 20，合计为 30。查看 `report.md` 卡片，确认整数合计与报告一致、发布副本与工作区最终版本一致后，点击「下载已核实副本」。

## 请求处理主线

```mermaid
sequenceDiagram
    autonumber
    actor User as 用户
    participant UI as 桌面端
    participant App as 会话与运行管理
    participant Agent as Agent 运行时
    participant Tools as 文件与发布工具
    participant Check as 交付核验

    User->>UI: 提交汇总任务
    UI-->>User: 展示交付要求
    User->>UI: 确认并授权读取
    UI->>App: 发送任务和条件
    App->>App: 加载历史与摘要
    App->>Agent: 创建并启动 Run
    Agent->>Check: 记录输入版本和报告初始状态
    loop 模型与工具调用
        Agent->>Agent: 请求模型
        Agent->>Tools: 按权限调用工具
        opt 发布报告
            Tools->>Check: 提交候选副本
            Check->>Check: 查回执并重算
            Check-->>Tools: 放行或说明原因
        end
        Tools-->>Agent: 返回内容或回执
        Agent->>Agent: 保存检查点
    end
    Agent->>Check: 回读报告和发布记录
    alt 交付条件全部满足
        Check-->>Agent: 返回核验结果和副本信息
    else 合计不符或输入版本变化
        Check-->>Agent: 标明不符项或待核实项
    end
    Agent-->>App: 返回执行结果
    App-->>UI: 返回交付记录
    UI-->>User: 展示核验明细
```

上图以桌面端的销售表任务为例。桌面端经 FastAPI 和 WebSocket 接入，CLI 在进程内调用同一套会话服务。定时任务到点后，`AutomationScheduler` 通过 `ConversationService` 投递任务。执行层（Agent Harness）统一管理模型调用、工具权限、检查点和交付核验。

运行状态 `completed` 表示本次执行结束。对已声明的交付条件，`verification` 另外记录已满足、未满足或待核实。例如，运行期间原表发生变化时，整数合计会标为待核实。这里的「发布」指在本机保存一份可下载的托管副本。

## 核心能力

一项工作可以跨多次运行。例如，排查接口超时可以先定位日志，暂停后再补回归用例，最后沿用已有证据生成交接报告。

### 🧭 任务规划与定时执行

处理陌生项目时，可以先让助理排查日志、列出涉及的文件和下一步计划。对已经确定做法的工作，可以直接执行或安排时间。

- 执行模式 — 普通模式按权限调用工具。规划模式先做只读调查，生成待确认的计划。
- 任务进度 — `Task` 记录跨轮次的目标和步骤，`Run` 记录一次执行。恢复任务时保留原运行记录。
- 定时调度 — 支持单次、固定间隔和 Cron 计划，桌面端可以暂停、恢复或取消计划。按时触发需要本地后端保持运行。计划按保存的指令执行，桌面端单次确认的 CSV 读取授权不会随计划复用。
- 重启与失败 — 同一数据库由一个宿主负责恢复和调度。启动时检查全部遗留运行，按计划和时点认领工作。计划显示「已触发」后，可在执行记录里查看本轮结果。
- 条件跟进 — 授予后台读取权限后，再确认核对时间和补查窗口。到期直接检查文件属性或邮件头，无需调用模型。桌面端的「自动化 → 条件跟进」显示核对依据与提醒回执。
- 持续委托 — 为同一个目标列出核对时点、优先级和提醒上限。重启后保留已用次数与判断记录。多项委托共用[本机每日额度](docs/personal-agent.md#核对与提醒额度)，临近截止的事项可以使用预留额度。

在[自动化页面](docs/workspace-guide.md#核对定时计划)查看下次执行时间。实现见[任务模型](backend/app/task/models.py)与[调度器](backend/app/automation/scheduler.py)。

### 🔍 断点恢复与交付核验

如果报告已经写完，程序却在收到写入回执前退出，恢复时需要先查清这次写入是否生效。

- 断点续接 — 模型请求前和工具调用前后保存检查点。恢复时创建后继 Run，同一断点的并发恢复请求通过 SQLite 事务去重。
- 操作查证 — 对已派发但缺少回执的写入，先核对工作区版本和托管记录。外部操作需要目标系统提供可查询记录或幂等键，证据不足时保留待核实状态。
- 中文文件名 — 发送 `创建 文件清单.md` 时，系统按完整文件名核验。文件名容易与指令混淆时，可以用引号标明[目标路径](docs/runtime-verification.md#中文文件名与交付路径)。
- 文件核验 — 按已确认的要求检查文件是否新建、内容是否匹配、指定列的整数合计是否正确，以及发布副本是否对应最终版本。
- 交付依赖 — 在「自动化 → 交付依赖」选择任务，授权引用另一项任务的已核验版本。复核发现源表变化时，标记相关汇总和草稿待复核，保留历史副本。
- 桌面输入 — 写入后回读目标控件。窗口或控件身份发生变化、无法回读时，保留待核实状态。

核验条件与恢复流程见[交付核验说明](docs/runtime-verification.md)，中断后的操作入口见[工作区指南](docs/workspace-guide.md)。

### 🧠 分层记忆与上下文管理

核心偏好随请求带入，普通记忆按当前任务召回。例如，报告的固定格式可以跨会话复用，核算时需按本次任务的授权读取原表。

- 跨会话召回 — 默认通过 SQLite FTS5 检索普通记忆，按需读取正文。配置向量服务后，用 RRF 合并关键词与向量检索排名。
- 记忆维护 — 在「更多工具 → 长期记忆」查看普通记忆的当前版本、正文读取次数和最近更新原因。可选的融合记忆按字段校验原文证据和版本，冲突值留待确认。
- 日常偏好 — 在 Windows 桌面端[开启学习](docs/daily-preferences.md)，让助手参考你明确交代的做法。另行开启主动使用后，助手还可以参考独立任务中多次一致的选择。两个开关默认关闭。打开「管理 → 查看学习记录」可逐条撤回。
- 上下文压缩 — 桌面端默认按高低水位保留工具结果，优先精简较早的输出，再把早期对话整理成滚动摘要。可在「设置 → 高级 → 上下文」更改策略。CLI 默认使用固定额度。
- 调用预算 — 主模型、摘要和恢复后的调用共用执行链预算。运行记录分别展示请求次数、已确认用量和待确认请求。

融合记忆默认关闭，启动后端前设置 `TASKMIND_FUSION_MEMORY=1` 可启用。详见[融合记忆](docs/memory-fusion.md)、[工具结果预算](docs/context-budget.md)与[用量统计](docs/run-budget.md)。

### 🤝 子 Agent 委派与通信

在桌面普通会话里输入“帮我写一份交接简报，再独立审核一遍”，附上材料。两位助手并行起草、审阅，主助手在原对话交付合稿。核对两份清单也可自动分工。进度随回复显示，通常共调用模型三次。

桌面端默认按需协作，在「设置 → 高级 → 协作方式」可关闭或允许自主委派。CLI 默认关闭，启动前设置 `TASKMIND_SUBAGENTS=1` 可启用自主委派。

- 任务委派 — 同步委派等待结果，后台委派返回作业编号。父 Agent 可以向同一个子 Agent 继续追问，并负责最终答复。
- 定向投递 — 父 Agent 可用 `deliver_to` 指定同一父会话下的接收方。提交结果、投递消息和登记回执在同一事务内完成。
- 中途更正 — 普通消息排到下一次任务。紧急更正在结果提交前到达时，子会话丢弃旧草稿并重新推理。
- 后台恢复 — 持久收件箱保存消息。作业租约到期后可重新认领，旧执行实例的迟到结果会被拒绝。

子会话使用父级提供的材料和自身历史，无法直接访问工作区文件、Shell 或 MCP。工具用法和预算分配见[子 Agent 通信](docs/subagent-communication.md)。

### 🧰 Skills 与 MCP 扩展

重复使用的操作步骤可以整理成 `SKILL.md`，外部工具可以通过 MCP 接入。两者都能在桌面端「设置 → 扩展能力」中管理。

- 按需加载 — 先提供技能名称和适用场景，匹配后通过 `skill_read` 读取正文。项目级技能优先于用户级同名技能。
- 技能学习 — 从已完成的任务中提炼候选做法，在 CLI 用 `/skill-candidates` 查看，人工审核后发布。
- 统一导入 — 预览逐项显示 MCP 工具权限。服务在 JSON 中指定的 `permission` 优先，未指定时沿用所选默认值，初始为「需要审批」。
- 批量安装 — 写入前检查重名和停用项。写入失败时清理本批新增的技能，保留原有内容。

操作步骤见[统一导入与权限核对](docs/workspace-guide.md#统一导入与权限核对)、[编写报告核对技能](docs/workspace-guide.md#编写报告核对技能)与[MCP 配置](docs/sandbox.md#添加-mcp-服务)。

### 🛡️ 工具权限与执行记录

每次调用都遵循当前任务的权限规则。历史偏好用于理解任务，涉及文件读写、桌面输入和外部服务时，分别检查本次授权。

- 操作审批 — 需要审批的调用会展示操作内容，用户可在独立审批窗口中决定是否放行。
- 进程隔离 — Windows 受限 Shell 和隔离模式的本地 stdio MCP 使用 AppContainer 与 Job Object。显式信任的宿主模式使用当前用户权限。
- 个人连接 — 在桌面主窗口指定文件或邮件并设置授权期限。文件连接读取属性，Gmail 申请邮箱级元数据权限，依据所选会话的邮件头核对回复。手动核对结果保留在本机。
- 执行追踪 — 在「执行详情」中查看模型步骤、工具调用和上下文用量。CLI 可用 `/trace <Run ID>` 查看对应轨迹。

会话和运行记录保存在本机。模型请求会将选入上下文的内容发送到配置的模型端点。向量检索和联网工具按各自配置访问外部服务。详见[沙箱范围](docs/sandbox.md)与[个人连接授权](docs/personal-agent.md#使用个人连接)。

## 组件职责

| 组件 | 职责 |
| :--- | :--- |
| [Electron / React 工作区](desktop/src/) | 提交任务、确认交付条件、展示审批请求和核验明细 |
| [FastAPI Host](backend/app/server/) / [CLI](backend/app/models/chat.py) | 分别提供本机 WebSocket 接口和命令行入口 |
| [ConversationService](backend/app/conversation/service.py) | 读取会话历史和摘要，接收手动输入与定时任务，保存本轮对话 |
| [AutomationScheduler](backend/app/automation/scheduler.py) | 计算下次触发时间，到点向目标会话投递任务 |
| [MandateService](backend/app/mandate/service.py) | 保存跟进约定、核对授权与事实、记录提醒和桌面回执 |
| [TaskDependencies](backend/app/task/dependencies.py) | 校验任务间的版本引用，向受影响的下游传播复核要求 |
| [RunManager](backend/app/run/manager.py) | 创建、查询、暂停、取消和恢复一次执行 |
| [AgentRuntime / AgentLoop](backend/app/agent/) | 组装上下文、请求模型、调度工具调用并保存检查点 |
| [ContextManager](backend/app/context/) / [MemoryManager](backend/app/memory/) | 管理请求预算、滚动摘要和跨会话记忆 |
| [Skills](backend/app/skills/) / [MCP](backend/app/mcp/) | 发现技能、按需加载操作规范并接入外部工具 |
| [子 Agent 调度器](backend/app/delegation/) | 管理独立子会话、后台作业、收件箱和定向投递 |
| [Checkpoint](backend/app/checkpoint/) / [Trace](backend/app/trace/) | 保存恢复点、操作回执、请求用量和执行事件 |
| [DeliverySession](backend/app/verification/session.py) / [Artifact](backend/app/artifact/) | 记录交付条件、复算业务结果、核对文件与托管副本 |

## 评测与证据边界

[调度恢复、条件跟进与交付依赖](docs/evaluation-results.md#调度恢复条件跟进与交付依赖)覆盖同库竞争、进程中断、改约、撤权、丢回执与源表换版。Gmail 使用模拟接口。

[持续委托与日常偏好](docs/evaluation-results.md#持续委托与日常偏好)通过桌面协议复测重启续查、临期额度和跨会话纠正。[桌面会话实测](docs/evaluation-results.md#桌面会话实测)使用本机模型和合成材料，检查协作写作、连续读取和偏好撤回。

[调度、交付与导入回归](docs/evaluation-results.md#调度交付与导入回归)覆盖重启后恢复计划、投递失败后的下一次执行、中文路径回读和混合导入失败重试。

[离线回归](backend/tests/README.md)使用临时工作区、固定模型响应和模拟服务，检查权限、任务状态与文件结果。[故障注入测试](https://github.com/Tassel9/TaskMind/issues/2)在操作生效后中断进程，恢复后核对写入和发布的实际次数。Gmail 连接使用模拟 Google 接口验证，真实账号接入待验证。

真实模型评测使用合成任务，按模型版本、输入材料和工具预算分别比较。[上下文预算](docs/context-budget.md)检查多次读取能否保留关键证据，[融合记忆](docs/memory-fusion-evaluation.md)分别检查并发写入和跨会话召回，[子 Agent 通信](docs/subagent-communication.md)区分已有接收会话与临时创建会话的开销。

各组数据、失败样例和历史版本见[评测结果与原始记录](docs/evaluation-results.md)。模型费用按实验当时的价格估算。可选策略的启用条件、复测和回退方式见[自适应 Harness](docs/adaptive-harness.md)。

## 技术栈

| 层次 | 技术 | 用途 |
| :--- | :--- | :--- |
| 应用与接口 | Python、FastAPI、Pydantic、AsyncIO | 会话与运行管理、请求校验和事件推送 |
| 模型 | DeepSeek、Qwen、OpenAI、Anthropic | 模型推理、工具调用、对话摘要和记忆整理 |
| Agent 执行 | AgentLoop、Skills、MCP | 执行任务、加载操作规范、调用本地和外部工具 |
| 存储与检索 | SQLite、FTS5、向量检索、RRF | 会话与检查点持久化、记忆检索与排序 |
| 定时任务 | APScheduler | 单次和周期任务调度 |
| Windows 集成 | AppContainer、Job Object、UI Automation | 限制子进程、操作桌面控件和回读输入 |
| 桌面端 | Electron、React、TypeScript、Vite | 本地工作区、独立审批窗口和交付物预览 |

<a name="快速开始"></a>

## 本地运行

### 环境要求

| 组件 | 要求 | 说明 |
| :--- | :--- | :--- |
| 系统 | Windows、PowerShell | 桌面端、凭据管理器和进程隔离 |
| Python | 3.12 或 3.13 | 后端和 CLI，CI 使用 3.12 |
| Node.js | 22 和 npm | 桌面端开发与构建，使用 CLI 时可跳过 |
| 模型 API | 一个可用的 API Key | 任选 DeepSeek、Qwen、OpenAI 或 Anthropic |

### 1. 准备配置

在仓库根目录打开 PowerShell，创建虚拟环境并启动模型配置向导。

```powershell
Set-Location backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m app --setup
```

选择提供商，确认模型名称和 API 地址，输入密钥并保存。以 DeepSeek 为例，默认模型名为 `deepseek-flash`。向导将密钥保存在 Windows 凭据管理器中。

看到「现在进入 TaskMind？」时，**桌面端用户输入 `n`，继续第 2 步**。使用 CLI 可以直接按回车进入对话，常用命令见第 4 步。

也可以跳过向导，按[配置示例](backend/.env.example)填写 `backend/.env`。已保存的模型设置及对应凭据优先，其次是进程环境变量和 `.env`。OpenAI 默认使用 Responses API，接入只支持 Chat Completions 的端点时设置 `OPENAI_API_STYLE=chat_completions`。完整字段见[模型配置](backend/app/models/config.py)。

### 2. 启动本地服务

在刚才的 `backend` 终端执行以下命令，保持服务运行。

```powershell
.\.venv\Scripts\python.exe -m app.server --port 8000
```

另开一个 PowerShell 窗口，从仓库根目录检查服务状态。

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
```

正常时返回 `status=ok`、提供商和模型名。桌面端通过 `ws://127.0.0.1:8000/rpc` 接收事件。若后端改用 8001 端口，在第二个窗口设置 `$env:VITE_AGENT_SERVER_URL = 'http://127.0.0.1:8001'`。

### 3. 启动桌面端

在第二个窗口安装依赖并启动 Electron。

```powershell
Set-Location desktop
npm ci
npm run electron:dev
```

<a name="第一个任务"></a>

**验证第一个任务**

在仓库根目录创建 `workspace/` 文件夹（已有则沿用）。确认其中没有同名的 `sales.csv` 和 `report.md`，再新建 UTF-8 文件 `workspace/sales.csv`。

```csv
amount
10
20
```

在桌面端点击「新建任务」，保持普通模式，直接发送以下请求。

> 请汇总 sales.csv 的 amount 列，按“合计=整数”格式在根目录新建 report.md，并发布该文件。

选择「重算 CSV 单列整数合计」，核对文件和列名后点击「授权读取并发送」。打开 `workspace/report.md` 应看到一行 `合计=30`。在交付卡片中按[项目预览](#项目预览)核对输入版本、输出文件、整数合计和发布副本。

### 4. 使用 CLI 独立运行

CLI 在进程内启动运行时。完成第 1 步后，先停止使用同一数据库的 Host，再在 `backend` 目录执行以下命令。切回桌面端时先退出 CLI。

```powershell
.\.venv\Scripts\python.exe -m app
```

输入 `/new` 新建会话，`/sessions` 查看历史，`/runs` 查看执行记录。用 `/checkpoints` 找到检查点，`/run recover <Run ID>` 恢复中断的运行。完整命令见 `/help`。

## 目录结构

```text
TaskMind
├── backend/                         # Python 后端
│   ├── app/
│   │   ├── conversation/、run/、task/     # 会话、执行与跨轮任务
│   │   ├── agent/、models/、context/      # Agent 循环、模型适配与上下文
│   │   ├── memory/、skills/、mcp/         # 记忆、技能和扩展
│   │   ├── tools/、approval/、sandbox/    # 工具、审批与隔离
│   │   ├── automation/、delegation/       # 定时任务与子 Agent
│   │   ├── mandate/、connectors/          # 条件跟进与授权核对
│   │   ├── checkpoint/、trace/            # 断点、回执与执行记录
│   │   ├── verification/、artifact/        # 交付核验与本机副本
│   │   └── server/                        # FastAPI 与 WebSocket RPC
│   └── tests/                       # 离线测试、模型评测和历史报告
├── desktop/                         # 桌面端
│   ├── electron/                    # 主进程与预加载脚本
│   └── src/                         # React 工作区和 RPC 客户端
├── docs/                            # 功能说明、截图与评测记录
└── workspace/                       # 本机工作区，首次使用时创建
```

本地状态默认保存在 `backend/.taskmind/`。`taskmind.db` 保存会话、运行与检查点，`tasks/`、`memory/` 和 `artifacts/` 分别存放任务、记忆和交付副本。工作区操作见[使用指南](docs/workspace-guide.md)，桌面端设计见[界面说明](desktop/REDESIGN.md)。

## 本地回归

完成依赖安装后，在仓库根目录执行以下命令。

```powershell
Push-Location backend
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q tests/offline/verification/test_csv_sum.py tests/offline/checkpoint/test_operation_recovery.py
.\.venv\Scripts\python.exe -m pytest -q tests/offline/automation/test_automation.py tests/offline/verification/test_delivery_paths.py
.\.venv\Scripts\python.exe -m pytest -q tests/offline/automation/test_claims.py tests/offline/run/test_ownership.py tests/offline/mandate tests/offline/server/test_mandate_integration.py tests/offline/task/test_dependencies.py
.\.venv\Scripts\python.exe -m pytest -q tests/offline/extensions/test_extensions_rpc.py tests/offline/extensions/test_import_batch.py
Pop-Location

Push-Location desktop
npm test
npm run build
Pop-Location
```

后端示例覆盖 CSV 合计、输入版本变化、禁止发布、中断恢复、计划调度、中文路径和批量导入。完整离线回归可在 `backend` 目录运行 `.\.venv\Scripts\python.exe -m pytest`，Windows 下部分用例需要创建符号链接的权限。桌面端构建包含类型检查、Vite 打包和 Electron 编译。

[后端测试指南](backend/tests/README.md)列出了单独调用真实模型的评测命令，运行时会产生 API 费用。自动化检查见 [CI 配置](.github/workflows/ci.yml)。
