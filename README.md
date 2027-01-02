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

  <p>TaskMind 是面向个人和团队的 <strong>AI 助理</strong>。在 Windows 上，让多个 Agent 分工处理文件、核对结果并跟进待办。团队也可以自托管服务，跨设备提交任务、审批草稿和下载交付物。</p>
  <p><a href="https://github.com/Tassel9/TaskMind/releases/latest">Windows 下载</a> · <a href="#环境要求">源码与 CLI</a> · <a href="backend/app/server/governed/README.md">自托管</a> · <a href="CHANGELOG.md">更新记录</a></p>
</div>

## 项目解决什么问题

周六两个人去看展，你把高铁和大巴的票价、用时交给 TaskMind，让它算出往返总价，再请另一位 Agent 独立复核。表格排好后，你可以直接问“第二种贵多少，能省多少时间”，也可以让它在出发前检查电子票是否已经保存。

- **接着上次的结果问** — 助手按表格里的顺序理解“第二种”。跨会话可以检索相关记忆，开启偏好学习后还能查看和撤回记录。
- **核对实际交付** — 处理本地文件时，可以约定检查条件。例如汇总销售表后，TaskMind 会按你确认的列名重算合计，再核对报告里的数字。
- **到点再跟进** — 经你授权后，助手检查指定文件是否非空，或核对选定邮件是否已有直接回复。条件满足后停止提醒。

**选择使用方式**

| 你想做什么 | 从哪里开始 | 任务由谁执行 |
| :--- | :--- | :--- |
| 在自己的电脑上处理文件、对话和提醒 | [安装 Windows x64 稳定版](https://github.com/Tassel9/TaskMind/releases/latest) | 桌面端自动启动本机服务 |
| 在终端使用个人助理或开发桌面端 | [本地源码与 CLI](#环境要求) | CLI 在进程内执行，桌面端连接本机服务 |
| 让团队定时起草周报，换一台电脑审批和下载 | [自托管服务](backend/app/server/governed/README.md) | 服务器保存任务和审批记录，可将推理分配给独立 Worker |

Windows **v0.2.0** 安装包提供个人桌面端。自托管服务和服务器登录窗口需要从源码运行，当前内置文本写作 Agent。

个人模式的会话和执行记录保存在本机。选入上下文的内容会发送给配置的模型服务。后台核对文件或邮件需要[单独授权](docs/personal-agent.md#使用个人连接)。

## 项目预览

**在个人桌面端提交出行方案**

![在 TaskMind 桌面端输入高铁和大巴的单程票价、用时及排序要求](docs/images/taskmind-trip-input.png)

用户提供两种交通方式的单程票价和用时，要求按两人往返总价排序并独立检查计算结果。三张截图来自同一次 Windows 个人桌面会话，使用本机 Qwen4 模型和模拟票价。

**并行起草与独立审阅**

![TaskMind 在同一条回复中展示分工进度和按总价排序的交通费用表](docs/images/taskmind-trip-draft.png)

一位助手整理费用表，另一位独立核对原始数据和计算要求。主助手将大巴排在第一行，高铁排在第二行，两人往返分别为 200 元和 320 元。展开「协作完成」可以查看分工记录。

**按上一轮的展示顺序追问**

![用户用第二种和第一种指代两种方案，TaskMind 回答往返差价和单程节省的时间](docs/images/taskmind-trip-follow.png)

原始消息先列高铁，费用表先列大巴。用户追问“第二种比第一种一共多花多少钱”时，主助手沿用表格顺序，算出高铁两人往返多花 120 元，单程节省 45 分钟。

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
            Agent->>Team: 按原始数据整理费用表
            Team-->>Agent: 返回草稿
        and 独立审阅
            Agent->>Team: 复核票价、人数与行程
            Team-->>Agent: 返回核对意见
        end
        Agent->>Agent: 结合会话历史汇总两份结果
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

示例中的两条消息共用一个会话，各自对应一次执行（`Run`）。第一轮命中桌面端默认的「按需协作」规则。在材料长度和调用预算允许时，两个子 Agent 并行处理当前消息，主助手结合会话历史汇总结果。第二轮沿用同一会话，由主助手直接根据上一轮表格回答。

个人桌面端通过 FastAPI 和 WebSocket 访问 `ConversationService`，CLI 在进程内调用同一服务。定时任务由 `AutomationScheduler` 到点投递。条件跟进按授权直接检查文件属性或邮件头，核对过程无需调用模型。

## 核心能力

### 👥 自托管与团队审批（源码）

周五下班前，执行者上传本周进展，约定周一早上生成周报。服务器接收任务后，提交人可以关闭桌面端。审批人在另一台电脑上查看草稿，批准后团队成员就能下载发布版本。

- 团队权限 — 按工作区分配所有者、管理员、执行者、审批人和查看者。团队可以设置每日任务额度、查询用量和审计记录，或为自动化任务签发限期服务身份。
- 设备授权 — 个人空间可以委托指定设备读取已授权的文件版本，或在设备端确认后把交付物保存为新文件。设备离线时，依赖它的任务等待重连。团队任务使用成员主动上传的文本附件。
- 执行与接管 — 默认使用 SQLite 和内置执行器。可接入独立 Worker，按需迁移到 PostgreSQL。节点失联后，其他节点可接续已保存的结果。模型已调用但结果未知时，任务进入待核实状态，避免重复调用。每个部署同时运行一个控制服务。

[初始化与登录](backend/app/server/governed/README.md) · [团队与权限](backend/app/server/governed/TEAMS.md) · [设备授权](backend/app/server/governed/DEVICE.md) · [多节点部署与回退](backend/app/server/governed/CLUSTER.md)

### 🧭 任务规划与主动跟进

定时任务按计划向会话投递指令。条件跟进直接核对授权对象的状态，例如出发前检查电子票文件是否已经保存。

- 任务规划 — 普通模式按权限执行。规划模式先做只读调查，列出计划供你确认。`Task` 保存跨轮目标，`Run` 记录一次执行。
- 定时执行 — 支持单次、固定间隔和 Cron。创建后在「自动化」核对下次执行时间，按需暂停或恢复。本地任务到点时，需要保持后端运行并选中任务所属的工作区。
- 条件提醒 — 在「设置 → 连接」指定文件，例如 `出行/电子票.pdf`，授权后台核对并约定时间。文件非空就结束，未查到和无法确认会分别提示。这一步检查文件属性，票面内容和有效性需另行核实。
- 邮件核对 — 在「设置 → 连接」用客户端授权码[连接 QQ 邮箱](docs/personal-agent.md#连接-qq-邮箱)，或授权 Gmail 读取邮箱元数据。选中来信后，TaskMind 通过邮件头核对你是否已直接回复，不读取正文和附件，也不发信。
- 持续委托 — 可以约定多个核对时点、优先级和提醒上限。例如跟进一封活动邀请，查到对应回复后停止后续检查。

详见[定时计划](docs/workspace-guide.md#核对定时计划)、[条件提醒](docs/personal-agent.md#设置一次条件提醒)和[持续委托](docs/personal-agent.md#设置持续委托)。

### 🧠 分层记忆与个人习惯学习

会话历史用于解析“第二种”等指代。跨会话检索提供相关事实，偏好服务根据用途和当次要求判断哪些个人选择可以复用。

- 跨会话记忆 — 核心偏好随请求带入，普通记忆默认通过 SQLite FTS5 检索，按需读取正文。配置向量服务后，用 RRF 合并关键词与向量检索结果。
- 明确偏好 — 在「更多工具 → 长期记忆 → 日常偏好」开启学习后，可以直接告诉助手希望长期沿用的做法。
- 习惯学习 — 例如，用户多次为自用记事本选择深蓝色。系统核对独立选择的来源、用途和候选项。另行开启「主动使用」后，助手可以在同类选择中参考这项习惯。学习和主动使用默认都关闭。
- 临时例外 — 当次明确指定的要求优先。按 Ctrl + K 选择「本次不用日常偏好」可跳过学习和使用。在「管理 → 查看学习记录」撤回单条选择后，系统按剩余记录重算。

[日常偏好与个人资料](docs/daily-preferences.md)介绍适用范围和撤回方式。[融合记忆](docs/memory-fusion.md)是可选策略，默认关闭，启用后按字段核对原文和版本，冲突值留待确认。

### 🔍 上下文工程与工具结果预算

连续读取多份文件时，早期结果和最新消息会占用同一个上下文窗口。`ContextManager` 根据窗口余量和运行预算分配空间，为模型输出保留额度。

- 多轮对话 — 优先保留近期消息，较早的对话整理成滚动摘要。压缩工具输出时保留调用与结果的对应关系。
- 工具结果 — 桌面端默认采用高低水位策略，余量充足时保留更多早期结果，接近预算上限时收紧额度。CLI 默认使用基础额度。
- 指定字段 — 逐个读取多份文件并提取同一字段时，若完整结果放不下，系统会尝试保留各文件中可核验的唯一原始记录。字段重复或来源无法核实时，沿用常规裁剪结果。
- 用量追踪 — 主调用、摘要和恢复后的调用共用执行链预算。可以在执行详情中查看每一步的上下文分配，在「设置 → 高级 → 上下文」切换策略。

详见[工具结果预算](docs/context-budget.md)、[运行预算与用量](docs/run-budget.md)和[上下文查看方式](docs/workspace-guide.md#查看模型读到了什么)。

### 🤝 多 Agent 协作与统一回复

主助手负责分配子任务、汇总结果和接收追问。桌面端在当前回复中展示协作进度和分工记录。

- 按需协作 — 桌面端用本地规则识别明确的分工、起草并审阅或两份材料对比请求。一次完整分工通常包含两次并行子调用和一次主答，共用本轮预算。
- 上下文隔离 — 两位助手使用相同模型，各自处理本条消息里的材料。子会话无法直接访问工作区文件、Shell 或 MCP。材料过长或预算不足时，主助手说明原因并直接回答。
- 自主委派 — 在「设置 → 高级 → 协作方式」可关闭协作或允许主助手自主委派。自主委派支持后台作业、对子会话继续追问，以及同一父会话下的定向消息。
- 消息与恢复 — 持久收件箱记录投递和回执。紧急更正在结果提交前到达时，子会话会丢弃旧稿并重新推理。中断恢复时复用已提交的分工结果。

详见[在原对话中分工](docs/workspace-guide.md#在原对话中分工)与[子 Agent 通信](docs/subagent-communication.md)。

### 🧰 Skills、MCP 与工具权限

`SKILL.md` 定义可复用的操作步骤，MCP 将外部服务接入工具调用流程。两者都可以在「设置 → 扩展能力」中管理。

- 按需加载 — 先提供技能名称和适用场景，匹配后通过 `skill_read` 读取正文。项目级技能优先于用户级同名技能。
- 技能学习 — 从已完成的任务中提取候选做法，用 CLI 的 `/skill-candidates` 查看，人工审核后发布。
- 导入与审批 — 导入前逐项预览权限。MCP 服务显式指定的 `permission` 优先，未指定时沿用所选默认值，初始为「需要审批」。涉及实际操作时，工具仍按本次授权执行。
- 进程隔离 — Windows 受限 Shell 和隔离模式的本地 stdio MCP 使用 AppContainer 与 Job Object。显式信任的宿主模式使用当前用户权限。

详见[扩展导入](docs/workspace-guide.md#统一导入与权限核对)、[技能示例](docs/workspace-guide.md#编写报告核对技能)与[沙箱范围](docs/sandbox.md)。

### 🛡️ 中断恢复与交付核验

文件写入成功后，进程可能在收到回执前退出。恢复流程结合检查点、操作回执和文件版本判断上一次写入是否已经生效。

- 断点恢复 — 模型请求前和工具调用前后保存检查点。恢复时创建后继 Run，通过 SQLite 事务避免同一断点被重复恢复。
- 操作回执 — 已派发的写入缺少回执时，先核对工作区版本和托管记录。外部系统缺少可查询记录或幂等依据时，保留待核实状态。
- 交付核验 — 按已确认的要求检查文件是否新建、文本是否匹配、CSV 单列整数合计是否正确，以及本机发布副本是否对应最终版本。依赖的源文件换版时，相关交付物可标为待复核。
- 文件预览 — 点击文件卡片可在右侧[查看发布版本并保存到工作区](docs/workspace-guide.md#预览和保存交付文件)。原件已修改时会另存副本。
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
| [自托管服务](backend/app/server/governed/app.py) / [Worker](backend/app/server/governed/worker.py)（源码） | 服务端核对身份与权限、调度任务并发布交付物，Worker 领取任务并回传写作结果 |

## 评测与证据边界

[自托管回归](backend/tests/offline/server/)用临时账号、模拟模型响应和独立测试库检查跨团队隔离、设备重连、审批去重、节点接管与存储切换。多进程测试在单机完成，实际容量取决于部署环境、模型延迟和服务商配额。

[桌面会话实测](docs/evaluation-results.md#桌面会话实测)用本机模型和合成材料检查协作写作、连续读取和个人选择。本页演示检查了并行分工、表格排序和跨轮指代，票价和用时均由输入提供。另一次日程调整测试中，模型算对了剩余时长，却给出了重叠的时段。涉及时间约束时仍需核对起止时间。

[上下文预算](docs/context-budget.md)以多次读取后能否答对原始问题为准，同时记录请求用量和成本。[记忆召回](docs/memory-fusion-evaluation.md)与[习惯学习](docs/evaluation-results.md#持续委托与日常偏好)分别检查跨会话检索、选择纠正和撤回。偏好测试采用模拟选择历史，长期效果仍需真实用户数据验证。

[离线回归](backend/tests/README.md)使用临时工作区、固定模型响应和模拟服务。[故障注入](https://github.com/Tassel9/TaskMind/issues/2)与[调度恢复测试](docs/evaluation-results.md#调度恢复条件跟进与交付依赖)在进程退出、授权撤销或回执丢失后，核对实际写入、投递和提醒次数。

[QQ 邮箱实测](docs/personal-agent.md#连接-qq-邮箱)覆盖真实账号登录、选择来信、未查见直接回复和撤销授权。查到本人直接回复后停止提醒的流程使用模拟邮件验证。Gmail 连接通过了模拟接口验证，真实账号待验证。

各组模型、数据、失败样例和费用见[评测结果与原始记录](docs/evaluation-results.md)。[扩展导入与交付回归](docs/evaluation-results.md#调度交付与导入回归)、[子 Agent 通信](docs/subagent-communication.md#四阶段实测)与[可选执行策略](docs/adaptive-harness.md)按各自记录的版本和配置复测。

## 技术栈

| 层次 | 技术 | 用途 |
| :--- | :--- | :--- |
| 应用与接口 | Python 3.12、FastAPI、Pydantic、AsyncIO | 会话与运行管理、请求校验和事件推送 |
| 模型 | DeepSeek、Qwen、OpenAI、Anthropic | 模型推理、工具调用、对话摘要和记忆整理 |
| Agent 执行 | AgentLoop、Supervisor、Skills、MCP | 管理模型循环、并行委派与工具调用 |
| 存储与检索 | SQLite、FTS5、可选向量检索与 RRF | 会话与检查点持久化、记忆检索与排序 |
| 自托管服务（源码） | FastAPI、SQLite、可选 PostgreSQL 与独立 Worker | 管理账号、团队、任务队列、执行租约和交付记录 |
| 定时任务 | APScheduler | 单次和周期任务调度 |
| Windows 集成 | AppContainer、Job Object、UI Automation | 限制子进程、操作桌面控件和回读输入 |
| 桌面端 | Electron 33、React 18、TypeScript、Vite | 本地工作区、独立审批窗口和交付物预览 |

<a name="快速开始"></a>

## 本地运行

**安装 Windows x64 客户端**

1. 打开[最新版本](https://github.com/Tassel9/TaskMind/releases/latest)，在「Assets」下载 `TaskMind-Setup-<版本号>-x64.exe` 和 `SHA256SUMS.txt`。v0.2.0 安装包未签名，请先[核对 SHA-256](CHANGELOG.md#安装与校验)，再运行安装向导。
2. 从桌面或开始菜单打开 TaskMind。客户端自带运行环境并自动启动本机服务。可以直接到「设置 → 连接」[连接 QQ 邮箱并选择来信](docs/personal-agent.md#连接-qq-邮箱)，邮件核对无需模型密钥。
3. 使用云端模型时，在「设置 → 模型」选择「默认提供商」，在下方「提供商配置」中选中同一家服务商，核对模型和地址后填写密钥，点击「保存模型设置」，再点「重启并应用」。已启动本机 Basalt 服务时，也可从聊天框的模型菜单「检测本机 Qwen4」并选用它。这次选择用于聊天，后台任务仍使用默认模型。

升级前先退出 TaskMind，再运行新版安装包。会话和设置保留在本机。版本变化见[更新记录](CHANGELOG.md)，构建与发布步骤见[版本发布指南](docs/releases.md)。

**自托管服务器与桌面登录（源码）**

按[部署指南](backend/app/server/governed/README.md)在 `backend` 目录初始化管理员、创建用户并配置模型，然后启动服务器。默认地址为 `http://127.0.0.1:8765`，跨设备连接使用 HTTPS。模型凭据由部署方配置。服务器运行时，在另一终端从仓库根目录打开独立的登录窗口。

```powershell
npm --prefix desktop ci
npm --prefix desktop run server
```

登录后，先在个人空间提交一项写作任务，核对草稿后批准并下载。要和同事协作，可[创建团队，分别指定执行者和审批人](backend/app/server/governed/TEAMS.md)。下文的本地服务和 CLI 使用个人数据库。

### 环境要求

| 组件 | 要求 | 说明 |
| :--- | :--- | :--- |
| 系统 | Windows、PowerShell | 桌面端、凭据管理器和进程隔离 |
| Python | 3.12 或 3.13 | 后端和 CLI，CI 使用 3.12 |
| Node.js | 22 和 npm | 桌面端开发与构建，使用 CLI 时可跳过 |
| 模型 API | 一个可用的 API Key | 任选 DeepSeek、Qwen、OpenAI 或 Anthropic |

**升级已有源码**　先[备份长会话数据](docs/releases.md#长会话轨迹的备份与回退)。新版轨迹会引用已保存的历史。降级时请保留新版数据副本，另行还原升级前的备份。源码版与安装版使用独立的 Windows 凭据，旧源码用户需按[升级说明](docs/workspace-guide.md#从源码启动开发版)重新配置密钥和邮箱授权。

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

**快速启动个人桌面端**　完成第 1 步后，在仓库根目录执行以下命令，开发版会自动启动本机服务和界面。使用此方式可以跳过第 2、3 步的启动命令，直接[验证多轮追问](#验证协作和多轮追问)。启动前请退出使用同一源码数据库的 CLI 或手动服务，并确保 5173 端口空闲。详见[开发版启动与热重载](docs/workspace-guide.md#从源码启动开发版)。

```powershell
npm --prefix desktop ci
npm --prefix desktop run live
```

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

<a name="验证协作和多轮追问"></a>

**验证协作和多轮追问**

点击「新建任务」，保持普通模式。左上角可以切换工作区，输入框左下角的回形针可以添加附件。点击右下角的模型名可切换模型，支持推理设置的模型还可以调整思考深度。

[项目预览](#项目预览)使用本机 Qwen4。若已在本机启动 Basalt，可在模型菜单选择「本机 Qwen4 · Basalt」。也可以直接用已配置的模型发送下面的请求。

> 周六两个人去看展，帮我整理一份交通费用表，再独立检查一下计算结果。按两人往返总价从低到高排序，保留单程用时，只给表格。<br>
> 高铁单程每人 80 元，车程 45 分钟。大巴单程每人 50 元，车程 90 分钟。

等第一轮结束，在原对话追问。

> 第二种比第一种一共多花多少钱？单程能省多少时间？用一句话回答。

核对第一轮表格是否按总价排列，第二轮是否沿用该顺序。示例中，高铁和大巴的单程票价相差 30 元，两人往返共四张单程票，差额为 120 元。单程用时相差 45 分钟。

**可选练习 · 出发前核对电子票**

在「设置 → 连接」中指定工作区文件 `出行/电子票.pdf`，勾选「允许后续跟进在后台核对」，[设置一次条件提醒](docs/personal-agent.md#设置一次条件提醒)。选择未来的核对时间和补查期限，确认后保持本地后端运行，并在检查时选中对应的工作区。到点时文件已存在且非空，跟进就会静默结束。在「自动化 → 条件跟进」中可以查看核对结果。

<a name="第一个任务"></a>

**可选练习 · 核验本地文件**

[销售表任务](docs/runtime-verification.md#从销售表到已核对的报告)演示如何独立核对计算结果。点击左上角的工作区名称，选择「在资源管理器中打开」。以当前选中的文件夹为准。安装版默认使用 `%LOCALAPPDATA%\TaskMind\Desktop\workspace`，源码版默认使用仓库根目录下的 `workspace/`。确认当前目录没有同名的 `sales.csv` 和 `report.md`，用 UTF-8 新建 `sales.csv`，三行依次为 `amount`、`10`、`20`。

在新会话[输入汇总要求](docs/images/taskmind-workspace.png)并点击「发送」。

> 请汇总 sales.csv 的 amount 列，按“合计=整数”格式在根目录新建 report.md，并发布该文件。

在「确认交付要求」中检查「内容核验」是否为「重算 CSV 单列整数合计」，[核对文件和列名](docs/images/taskmind-review.png)后点击「授权读取并发送」。单次授权只对本次任务生效。展开交付卡片核对输入版本，点击「预览」检查报告是否显示 `合计=30`。点击「保存已核实副本到工作区」后，可从提示中打开 `report.md` 所在的文件夹。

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
│   │   └── server/                        # 本地 Host 与 WebSocket RPC
│   │       └── governed/                 # 自托管服务、设备、团队与 Worker
│   └── tests/                       # 离线测试、模型评测和历史报告
├── desktop/                         # 桌面端
│   ├── electron/                    # 主进程与预加载脚本
│   ├── packaging/                   # Windows 安装包构建与卸载清单
│   └── src/                         # React 工作区和 RPC 客户端
├── docs/                            # 功能说明、截图与评测记录
└── workspace/                       # 本机工作区，首次使用时创建
```

Windows 安装版的默认工作区和本地状态分别位于 `%LOCALAPPDATA%\TaskMind\Desktop\workspace` 和 `%LOCALAPPDATA%\TaskMind\Desktop\backend\.taskmind`。从源码运行时，对应目录为仓库中的 `workspace/` 和 `backend/.taskmind/`。`taskmind.db` 保存会话、运行与检查点，`tasks/`、`memory/` 和 `artifacts/` 分别存放任务、记忆和交付副本。切换目录后，已开始的任务在原工作区继续。各工作区分别保存会话和草稿，定时触发与条件跟进随当前工作区切换。工作区操作见[使用指南](docs/workspace-guide.md)，桌面端设计见[界面说明](desktop/REDESIGN.md)。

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

后端示例覆盖桌面会话分工、偏好学习与撤回、工具结果预算、文件核验和运行管理。[自托管专项](backend/app/server/governed/CLUSTER.md)使用独立测试库验证 PostgreSQL 迁移与回退。未设置 `TASKMIND_TEST_DATABASE_URL` 时跳过相应测试。完整离线回归可在 `backend` 目录运行 `.\.venv\Scripts\python.exe -m pytest`，Windows 下部分用例需要创建符号链接的权限。桌面端构建包含类型检查、Vite 打包和 Electron 编译。

[后端测试指南](backend/tests/README.md)列出了单独调用真实模型的评测命令，运行时会产生 API 费用。自动化检查见 [CI 配置](.github/workflows/ci.yml)。参与开发请从 `dev` 创建分支，提交步骤见[贡献指南](CONTRIBUTING.md)。
