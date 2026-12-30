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

  <p>面向个人学习、项目开发和日常事务的 <strong>Personal Agent</strong>，支持 Windows 桌面端和命令行。</p>
  <p>TaskMind 能接着上次的进度帮你做事，从日常选择中学习你的习惯，按约定检查进展，在需要你处理时提醒你。</p>
</div>

## 项目解决什么问题

我是 2028 届学生，准备校招的同时，还要兼顾科研和个人项目。假设今晚只有两个小时，我得整理明早组会要用的实验图，复习 Java 后端面试常考的 Redis，还想给自己的 Agent 项目补几个测试。

我希望把这些事交代一次，之后就能接着做。比如到了复习时间，直接说“第二段改成模拟面试”。到了晚上九点，如果组会材料已经放好了，就省掉那条提醒。

TaskMind 把这些需求放在同一个工作区里处理。

- 根据可用时间和优先级拟一份安排，按要求分工核对，最后在原对话给出一份时间表。
- 记住刚才聊到的复习主题，围绕 Redis 出题，等我回答后再继续追问。
- 对照项目笔记和测试日志整理简历里的项目经历，标出哪些结论还缺实验依据。
- 开启日常偏好学习后，保留我明确交代的做法。另行开启主动使用后，还能参考我在同类任务中多次做出的选择。
- 按约定检查组会材料是否已经放好，或者面试邀请是否已经回复。查到相应记录就停止跟进。

当前版本支持对话、文件与桌面操作、定时任务和[条件跟进](docs/personal-agent.md)。聊天里拟出的时间表是一份建议。需要到点执行时，另行创建定时任务。后台核对文件或邮件需要指定对象并授权。

## 项目预览

**今晚两小时，怎么分给组会、面试和项目？**

![在 TaskMind 普通对话中输入晚上的可用时间、组会任务、Redis 复习和项目测试](docs/images/taskmind-evening.png)

在「新建任务」里说清可用时间和三件事的先后顺序。三张截图来自同一次 Windows 桌面会话，使用模拟日程和本机 Qwen4 模型。

**在原对话中分工，核对时间安排**

![同一条回复展示起草和独立审阅进度，以及从晚上七点到九点的三段安排](docs/images/taskmind-schedule.png)

一位助手拟时间表，另一位独立核对原消息里的时间和要求。主助手汇总后给实验图、Redis 和项目测试分别留出 40、50、30 分钟，也指出这两小时没有预留缓冲。点开「协作完成」可以查看分工。

**把“第二段”改成模拟面试**

![用户只提第二段，TaskMind 根据上文提出 Redis 缓存命中率下降的排查题](docs/images/taskmind-interview.png)

第二条消息只说“围绕原定的复习主题”。TaskMind 从上文找到 Redis，问了一道缓存命中率骤降、数据库压力飙升的排查题，等我作答。

## 请求处理主线

```mermaid
sequenceDiagram
    autonumber
    actor User as 用户
    participant UI as 桌面端
    participant App as 会话服务
    participant Run as 运行管理
    participant Agent as 主助手
    participant Team as 子 Agent
    participant Tools as 工具与核验

    User->>UI: 输入任务或追问
    UI->>App: 发送消息和会话标识
    App->>App: 读取近期对话与滚动摘要
    opt 偏好适用
        App->>App: 核对个人选择与适用范围
    end
    App->>Run: 携带历史和本轮要求启动执行
    Run->>Agent: 准备任务上下文与调用预算
    alt 按需协作且预算充足
        par 起草
            Agent->>Team: 按本条消息拟时间表
            Team-->>Agent: 返回草稿
        and 独立审阅
            Agent->>Team: 核对原始时段与时长
            Team-->>Agent: 返回核对意见
        end
        Agent->>Agent: 结合对话历史和两份结果合稿
    else 普通追问或工具任务
        loop 直到得到回答或触发停止条件
            Agent->>Agent: 整理上下文并请求模型
            opt 请求工具
                Agent->>Tools: 检查权限并按需申请审批
                Tools-->>Agent: 返回结果或拒绝原因
                Agent->>Agent: 保存执行检查点
            end
        end
        opt 已约定文件交付条件
            Agent->>Tools: 回读文件与操作回执
            Tools-->>Agent: 逐项返回核验状态
        end
    end
    Agent-->>Run: 返回执行结果与用量
    Run-->>App: 记录本轮状态
    App-->>UI: 保存对话并返回结果
    UI-->>User: 在原对话展示回复
```

第一轮明确要求起草和独立检查，桌面端默认的「按需协作」会启动两个子会话。两位助手各自看到本条消息中的材料，审阅方独立检查原始要求。第二轮由主助手直接读取原会话历史，因此能把“第二段”对应到 Redis。前后两轮共用会话，各有一次执行记录。

桌面端通过 FastAPI 和 WebSocket 访问 `ConversationService`，CLI 在进程内调用同一服务。定时任务由 `AutomationScheduler` 到点投递。条件跟进按授权直接检查文件属性或邮件头，核对过程无需调用模型。

## 核心能力

### 🧭 任务规划与主动跟进

准备组会时，可以先让助手查看工作区、列出缺少的材料，也可以只约定晚上检查一次实验图。

- 任务规划 — 普通模式按权限执行。规划模式先做只读调查，列出计划供你确认。`Task` 保存跨轮目标，`Run` 记录一次执行。
- 定时执行 — 支持单次、固定间隔和 Cron。创建后在「自动化」核对下次执行时间，按需暂停或恢复。到点执行需要本地后端运行。
- 条件提醒 — 在「设置 → 连接」指定文件，例如 `组会/实验图.png`，授权后台核对并约定时间。文件非空就结束，未查到和无法确认会分别提示。这一步检查文件属性，图表内容需要另行核对。
- 持续委托 — 可以约定多个核对时点、优先级和提醒上限。比如检查自己是否已回复面试邀请，查到对应发件后停止后续检查。Gmail 需要单独授权邮箱元数据访问。

详见[定时计划](docs/workspace-guide.md#核对定时计划)、[条件提醒](docs/personal-agent.md#设置一次条件提醒)和[持续委托](docs/personal-agent.md#设置持续委托)。

### 🧠 分层记忆与个人习惯学习

“第二段”由当前对话解释。换个会话后，长期记忆和日常偏好分别提供相关背景和个人选择。

- 跨会话记忆 — 核心偏好随请求带入，普通记忆默认通过 SQLite FTS5 检索，按需读取正文。配置向量服务后，用 RRF 合并关键词与向量检索结果。
- 明确偏好 — 在「更多工具 → 长期记忆 → 日常偏好」开启学习后，可以直接告诉助手希望长期沿用的做法。
- 习惯学习 — 例如，在几次独立的复习卡片版式选择中，你都选了问答式。系统核对选择的来源和用途。另行开启「主动使用」后，助手可以在下次同类选择中参考这项习惯。学习和主动使用默认都关闭。
- 临时例外 — 当次明确指定的要求优先。按 Ctrl + K 选择「本次不用日常偏好」可跳过学习和使用。在「管理 → 查看学习记录」撤回单条选择后，系统按剩余记录重算。

[日常偏好与个人资料](docs/daily-preferences.md)介绍适用范围和撤回方式。[融合记忆](docs/memory-fusion.md)是可选策略，默认关闭，启用后按字段核对原文和版本，冲突值留待确认。

### 🔍 上下文工程与工具结果预算

排查项目测试失败时，前几次读取的日志可能正好包含关键报错。TaskMind 在模型窗口和本次运行预算内分配历史消息、工具结果和回答所需的空间。

- 多轮对话 — 优先保留近期消息，较早的对话整理成滚动摘要。压缩工具输出时保留调用与结果的对应关系。
- 工具结果 — 桌面端默认采用高低水位策略，余量充足时保留更多早期结果，接近预算上限时收紧额度。CLI 默认使用基础额度。
- 指定字段 — 逐个读取多份文件并提取同一字段时，若完整结果放不下，系统会尝试保留各文件中可核验的唯一原始记录。字段重复或来源无法核实时，沿用常规裁剪结果。
- 用量追踪 — 主调用、摘要和恢复后的调用共用执行链预算。可以在执行详情中查看每一步的上下文分配，在「设置 → 高级 → 上下文」切换策略。

详见[工具结果预算](docs/context-budget.md)、[运行预算与用量](docs/run-budget.md)和[上下文查看方式](docs/workspace-guide.md#查看模型读到了什么)。

### 🤝 多 Agent 协作与统一回复

从整理复习安排到核对两版项目描述，都可以在普通对话里提出要求。协作进度、最终答复和后续追问留在同一个窗口。

- 按需协作 — 桌面端用本地规则识别明确的分工、起草并审阅或两份材料对比请求。一次完整分工通常包含两次并行子调用和一次主答，共用本轮预算。
- 上下文隔离 — 两位助手使用相同模型，各自处理本条消息里的材料。子会话无法直接访问工作区文件、Shell 或 MCP。材料过长或预算不足时，主助手说明原因并直接回答。
- 自主委派 — 在「设置 → 高级 → 协作方式」可关闭协作或允许主助手自主委派。自主委派支持后台作业、对子会话继续追问，以及同一父会话下的定向消息。
- 消息与恢复 — 持久收件箱记录投递和回执。紧急更正在结果提交前到达时，子会话会丢弃旧稿并重新推理。中断恢复时复用已提交的分工结果。

详见[在原对话中分工](docs/workspace-guide.md#在原对话中分工)与[子 Agent 通信](docs/subagent-communication.md)。

### 🧰 Skills、MCP 与工具权限

把复盘测试失败时常用的检查步骤写进 `SKILL.md`，也可以通过 MCP 接入已有工具。在「设置 → 扩展能力」中统一管理。

- 按需加载 — 先提供技能名称和适用场景，匹配后通过 `skill_read` 读取正文。项目级技能优先于用户级同名技能。
- 技能学习 — 从已完成的任务中提取候选做法，用 CLI 的 `/skill-candidates` 查看，人工审核后发布。
- 导入与审批 — 导入前逐项预览权限。MCP 服务显式指定的 `permission` 优先，未指定时沿用所选默认值，初始为「需要审批」。涉及实际操作时，工具仍按本次授权执行。
- 进程隔离 — Windows 受限 Shell 和隔离模式的本地 stdio MCP 使用 AppContainer 与 Job Object。显式信任的宿主模式使用当前用户权限。

详见[扩展导入](docs/workspace-guide.md#统一导入与权限核对)、[技能示例](docs/workspace-guide.md#编写报告核对技能)与[沙箱范围](docs/sandbox.md)。

### 🛡️ 中断恢复与交付核验

让助手把面试复盘写入文件后，即使程序中断，也能先查清上一次写入有没有生效，再决定从哪里继续。

- 断点恢复 — 模型请求前和工具调用前后保存检查点。恢复时创建后继 Run，通过 SQLite 事务避免同一断点被重复恢复。
- 操作回执 — 已派发的写入缺少回执时，先核对工作区版本和托管记录。外部系统缺少可查询记录或幂等依据时，保留待核实状态。
- 交付核验 — 按已确认的要求检查文件是否新建、文本是否匹配、CSV 单列整数合计是否正确，以及本机发布副本是否对应最终版本。依赖的源文件换版时，相关交付物可标为待复核。
- 桌面输入 — 写入后回读目标控件。窗口或控件身份变化、无法回读时，保留待核实状态。

`completed` 表示本轮执行结束。`verification` 单独记录各项交付要求已满足、未满足或待核实。详见[从断点继续](docs/workspace-guide.md#从断点继续)与[交付核验](docs/runtime-verification.md)。

## 组件职责

| 组件 | 职责 |
| :--- | :--- |
| [Electron / React 工作区](desktop/src/) | 在原对话提交任务、展示协作进度、回复与交付结果 |
| [FastAPI Host](backend/app/server/) / [CLI](backend/app/models/chat.py) | 分别提供本机 WebSocket 接口和命令行入口 |
| [ConversationService](backend/app/conversation/service.py) | 读取会话历史和摘要，接收手动输入与定时任务，保存本轮对话 |
| [AutomationScheduler](backend/app/automation/scheduler.py) | 计算下次触发时间，到点向目标会话投递任务 |
| [MandateService](backend/app/mandate/service.py) | 保存跟进约定、核对授权与事实、记录提醒和桌面回执 |
| [TaskDependencies](backend/app/task/dependencies.py) | 校验任务间的版本引用，向受影响的下游传播复核要求 |
| [RunManager](backend/app/run/manager.py) | 创建、查询、暂停、取消和恢复一次执行 |
| [AgentRuntime / AgentLoop](backend/app/agent/) | 组装上下文、请求模型、调度工具调用并保存检查点 |
| [ContextManager](backend/app/context/) / [MemoryManager](backend/app/memory/) | 管理请求预算、滚动摘要和跨会话记忆 |
| [PreferenceService](backend/app/memory/preferences/service.py) | 核对独立选择和纠正记录，判断本次请求能否参考个人习惯 |
| [Skills](backend/app/skills/) / [MCP](backend/app/mcp/) | 发现技能、按需加载操作规范并接入外部工具 |
| [Supervisor](backend/app/delegation/) | 管理子会话、后台作业、收件箱和定向投递 |
| [Checkpoint](backend/app/checkpoint/) / [Trace](backend/app/trace/) | 保存恢复点、操作回执、请求用量和执行事件 |
| [DeliverySession](backend/app/verification/session.py) / [Artifact](backend/app/artifact/) | 记录交付条件、复算指定列的合计、核对文件与本机副本 |

## 评测与证据边界

[桌面会话实测](docs/evaluation-results.md#桌面会话实测)用本机模型和合成材料检查协作写作、连续读取和个人选择。上面的两轮演示验证了分工与追问。另一次测试把开始时间推迟到 20:00，模型算对了剩余的 20 分钟，却给出了相互重叠的时段。调整日程后仍需核对起止时间。

[上下文预算](docs/context-budget.md)以多次读取后能否答对原始问题为准，同时记录请求用量和成本。[记忆召回](docs/memory-fusion-evaluation.md)与[习惯学习](docs/evaluation-results.md#持续委托与日常偏好)分别检查跨会话检索、选择纠正和撤回。个人偏好使用模拟选择历史，长期使用能节省多少次重复说明仍需真实用户数据。

[离线回归](backend/tests/README.md)使用临时工作区、固定模型响应和模拟服务。[故障注入](https://github.com/Tassel9/TaskMind/issues/2)与[调度恢复测试](docs/evaluation-results.md#调度恢复条件跟进与交付依赖)在进程退出、授权撤销或回执丢失后，核对实际写入、投递和提醒次数。Gmail 连接通过了模拟接口验证，真实账号待验证。

各组模型、数据、失败样例和费用见[评测结果与原始记录](docs/evaluation-results.md)。[扩展导入与交付回归](docs/evaluation-results.md#调度交付与导入回归)、[子 Agent 通信](docs/subagent-communication.md#四阶段实测)与[可选执行策略](docs/adaptive-harness.md)按各自记录的版本和配置复测。

## 技术栈

| 层次 | 技术 | 用途 |
| :--- | :--- | :--- |
| 应用与接口 | Python 3.12、FastAPI、Pydantic、AsyncIO | 会话与运行管理、请求校验和事件推送 |
| 模型 | DeepSeek、Qwen、OpenAI、Anthropic | 模型推理、工具调用、对话摘要和记忆整理 |
| Agent 执行 | AgentLoop、Supervisor、Skills、MCP | 管理模型循环、并行委派与工具调用 |
| 存储与检索 | SQLite、FTS5、可选向量检索与 RRF | 会话与检查点持久化、记忆检索与排序 |
| 定时任务 | APScheduler | 单次和周期任务调度 |
| Windows 集成 | AppContainer、Job Object、UI Automation | 限制子进程、操作桌面控件和回读输入 |
| 桌面端 | Electron 33、React 18、TypeScript、Vite | 本地工作区、独立审批窗口和交付物预览 |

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

首次配置时向导默认选择 OpenAI。使用 DeepSeek 可输入 `deepseek`，默认模型为 `deepseek-flash`。确认模型名称和 API 地址，输入密钥并保存。密钥由 Windows 凭据管理器保管。

看到「立即测试连接？」时，按回车会向所选模型发送一次真实请求，可能产生费用。输入 `n` 跳过。

看到「现在进入 TaskMind？」时，**桌面端用户输入 `n`，继续第 2 步**。使用 CLI 可以直接按回车进入对话，常用命令见第 4 步。

也可以跳过向导，按[配置示例](backend/.env.example)填写 `backend/.env`。已保存的模型设置及对应凭据优先，其次是进程环境变量和 `.env`。OpenAI 默认使用 Responses API，接入只支持 Chat Completions 的端点时，可在「设置 → 模型 → API 格式」中选择对应格式，保存后重启后端。使用环境配置时设置 `OPENAI_API_STYLE=chat_completions`。完整字段见[模型配置](backend/app/models/config.py)。

会话和执行记录保存在本机。选入上下文的内容会发送到所配置的模型端点。向量检索和联网工具按各自配置访问外部服务。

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

**试一轮模拟面试**

点击「新建任务」，保持普通模式，复制下面的消息即可复现[项目预览](#项目预览)里的操作。

> 我是 28 届，正在准备 Java 后端实习。帮我写个今晚的时间表，再独立检查有没有冲突。<br>
> 今晚 19:00 到 21:00，先花 40 分钟整理明早组会的实验图，再用 50 分钟复习 Redis，剩下时间给 TaskMind 补测试。用编号列表就行。

等第一轮结束，在原对话追问。

> 第二段改成模拟面试吧。围绕原定的复习主题出一道 Java 后端实习面试题，只给题目，等我回答。

默认设置下，第一轮可以展开分工记录。第二轮的题目应围绕 Redis，具体问题随模型而变。

**让 TaskMind 到点再看一眼组会材料**

在「设置 → 连接」里指定工作区文件 `组会/实验图.png`，勾选「允许后续跟进在后台核对」，[设置一次条件提醒](docs/personal-agent.md#设置一次条件提醒)。选择未来的核对时间和补查期限，确认后保持本地后端运行。到点时文件已经存在且非空，跟进就会静默结束。想查看结果，可打开「自动化 → 条件跟进」。

<a name="第一个任务"></a>

**可选练习 · 核验本地文件**

[销售表任务](docs/runtime-verification.md#从销售表到已核对的报告)演示如何独立核对计算结果。在仓库根目录创建 `workspace/`（已有则沿用），确认没有同名的 `sales.csv` 和 `report.md`。用 UTF-8 新建 `sales.csv`，三行依次为 `amount`、`10`、`20`。

在新会话[输入汇总要求](docs/images/taskmind-workspace.png)，选择「重算 CSV 单列整数合计」，[确认文件和列名](docs/images/taskmind-review.png)后点击「授权读取并发送」。`report.md` 应显示 `合计=30`。展开[交付卡片](docs/images/taskmind-delivery.png)可核对输入版本和本机副本。单次授权只对本次任务生效。

### 4. 使用 CLI 独立运行

CLI 在进程内启动运行时。完成第 1 步后，先停止使用同一数据库的 Host，再在 `backend` 目录执行以下命令。切回桌面端时先退出 CLI。

```powershell
.\.venv\Scripts\python.exe -m app
```

输入 `/new` 新建会话，`/sessions` 查看历史，`/runs` 查看执行记录。用 `/checkpoints` 找到检查点，`/run recover <Run ID>` 恢复中断的运行。完整命令见 `/help`。

CLI 默认关闭子 Agent。要启用自主委派，可在启动前的 PowerShell 窗口设置 `$env:TASKMIND_SUBAGENTS = '1'`。要试用融合记忆，可在启动对应后端前设置 `$env:TASKMIND_FUSION_MEMORY = '1'`。桌面端已保存的协作方式优先于环境变量。

## 目录结构

```text
TaskMind
├── backend/                         # Python 后端
│   ├── app/
│   │   ├── conversation/、run/、task/     # 会话、执行与跨轮任务
│   │   ├── agent/、models/、context/      # Agent 循环、模型适配与上下文
│   │   ├── memory/、skills/、mcp/         # 长期记忆、习惯学习与工具扩展
│   │   ├── tools/、approval/、sandbox/    # 工具、审批与隔离
│   │   ├── automation/、delegation/       # 定时任务与多 Agent 协作
│   │   ├── mandate/、connectors/          # 持续委托与个人连接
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

完成依赖安装后，在仓库根目录运行这组离线测试。

```powershell
Push-Location backend
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q `
  tests/offline/server/test_subagent_desktop.py `
  tests/offline/server/test_preference_integration.py `
  tests/offline/server/test_desktop_context_budget.py `
  tests/offline/verification/test_csv_sum.py `
  tests/offline/run/test_run_manager.py
Pop-Location

Push-Location desktop
npm test
npm run build
Pop-Location
```

后端示例覆盖桌面会话分工、偏好学习与撤回、工具结果预算、文件核验和运行管理。完整离线回归可在 `backend` 目录运行 `.\.venv\Scripts\python.exe -m pytest`，Windows 下部分用例需要创建符号链接的权限。桌面端构建包含类型检查、Vite 打包和 Electron 编译。

[后端测试指南](backend/tests/README.md)列出了单独调用真实模型的评测命令，运行时会产生 API 费用。自动化检查见 [CI 配置](.github/workflows/ci.yml)。
