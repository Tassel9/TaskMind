# 自适应 Harness

TaskMind 依据历史轨迹提出工具选择、上下文压缩、只读子任务拆解和 CSV 交付策略。默认策略为 `baseline`。离线分析和配对评测均不会修改运行中的 Agent。

多轮实验的版本管理、父子审核、回退和五组对照见 [Harness 版本迭代与递归对照](harness-rsi.md)。

## 运行时策略

| 版本 | 生效条件 | 本次运行的变化 |
| --- | --- | --- |
| `tool_identifier_v1` | 模型用完整、多段标识搜索，当前允许检索的延迟工具中只有一项精确匹配 | 只加载该工具的定义。普通短词、自然语言及歧义匹配沿用目录排序。新命中仍从下一模型轮次起可用 |
| `record_preview_v1` | 旧的成功 `read_file` 回执在原预算下被压缩，用户明确点名一个唯一记录编号，头尾预览丢失了目标行 | 在同一位置重新编码为有效的工具回执，保留目标整行。替代预览与整次请求的估算 Token 均不得增加。保留原始消息和最近轮 |
| `record_preview_v2` | 用户明确给出一个相对路径和一个编号，历史中只有一次可匹配的成功读取 | 在已压缩的回执内保留以编号开头、字段带名称的完整记录。已归档内容先核对会话、工具调用 ID、长度和哈希。若整个工具轮已退出上下文，可在预算内提供归档引用，由模型按权限调用工具回查 |
| `isolated_evidence_v1` | 宿主预先绑定两份可独立查证的授权文本，合计至少 2,000 字符。根预算至少可容纳两个子请求和一次父端收尾 | 串行启动两个空历史、无工具的子运行。各自只见问题和一份快照。宿主检查行号范围并从原文回填引用、版本，父端判断是否冲突 |

所有策略都保留权限和预算检查。搜索目录会先按当前模式、技能约束和可见权限过滤，再截取结果。此权限修正也适用于基线。标识符匹配仅调整搜索结果，工具执行仍需显式模型调用。V2 对多源歧义、版本变化、CSV 或 TSV 表格沿用原预览。原始回执已截断时，保留可见的目标整行，否则只提示按证据编号回查。引用最多额外使用 256 个估算 Token，受本次压缩目标和输入预算约束。

宿主在创建运行时前设置 `$env:TASKMIND_ADAPTIVE_STRATEGY = 'record_preview_v2'`，或显式传入 `AgentRuntime(..., adaptive_strategy="record_preview_v2")`。一次运行最多启用表中一项。回退时将环境变量设为 `baseline` 并重新创建运行时。规划、观察、断点恢复、嵌套任务和已绑定交付核验的任务都关闭表中干预。CSV 提示继续单独使用下文的 `TASKMIND_HARNESS_POLICY`。

### 上下文准备与压缩时机

默认记录模型请求前缀，并在每次准备上下文时复用分词计数。计数缓存最多保存 4,096 项、合计 200 万字符，随本次准备结束释放。`MODEL_STARTED.context_triggers` 记录触发因素，`prefix_decision` 记录本地决策。`MODEL_COMPLETED.request_prefix` 比较本次与上次主请求交给 SDK 的消息、工具和设置，首轮没有可比较的前缀。服务端命中数量以模型用量回执为准。

在启动进程前设置下列 PowerShell 环境变量可运行这次评测的组合。三个开关可独立关闭，默认分别为 `baseline`、`false`、`false`。

```powershell
$env:TASKMIND_ADAPTIVE_STRATEGY = 'record_preview_v2'
$env:CONTEXT_TOOL_BATCH_ENABLED = 'true'
$env:CONTEXT_FLASH_COST_ENABLED = 'true'
```

- **批量精简**适用于用户明确要求最后若干份结果、连续成功读取不同文件且回执含归档标识的任务。原策略需要移除工具轮时，尝试保留读取路径和回执，把工具结果压到原预算的 65%。仅在保留最近所需正文且比原方案更小时采用。存在额外依赖、路径重复、结果缺失或达不到目标时沿用原策略。事件字段为 `batch_applied`。
- **按价格决定是否摘要**适用于官方 Flash 主模型与同一摘要模型，普通任务首步达到软线、尚无旧摘要、历史为完整文本对话且预算充足时生效。按预计 128 个摘要输出 Token、后续输入命中 95% 估算。无工具时计一轮，有工具时最多计三轮。两项都是预测参数。比较保留旧文本的输入费用与立即生成并读取摘要的费用，结果由 `context_cost_action` 记录。强制压缩线、未摘要块数限制和运行预算保持原有规则。实际费用另按服务端用量核算。

### 为工具回执分配预算

设置 `$env:CONTEXT_BUDGET_MODE = 'watermark'` 后启动后端即可试用固定高低水位。使用 `dynamic` 可按当前请求余量分配，使用 `ema` 可结合已结算的输入与后缀增长校准。默认值为 `base`。各模式共用现有的权限校验、归档、窗口上限和运行账本。详见[实现、开关与配对评测](context-budget.md)。

### 向宿主绑定只读任务

工具选择与压缩接入既有执行链。拆解需要宿主为本次请求单独构造工具，桌面端不会自动把工作区文档发送给子任务。以下片段使用宿主已经授权的问题、两份文本和已配置的模型注册表。

```python
from app.agent.runtime import AgentRuntime
from app.harness.decomposition import ReadSourcesTool, Source
from app.tools.registry import ToolRegistry

tools = ToolRegistry()
tools.register(ReadSourcesTool(
    registry,
    sources=(Source("A", approved_text_a), Source("B", approved_text_b)),
    question=approved_question,
    independent=True,
    provider="deepseek",
    model="deepseek-flash",
))
runtime = AgentRuntime(
    registry, tools, provider="deepseek", model="deepseek-flash",
    adaptive_strategy="isolated_evidence_v1",
)
result = await runtime.run(approved_question)
```

每份快照最多 7,000 字符。每次绑定的工具最多读取一次。单一来源、前后依赖或预算不足时直接返回带行号的原文。子任务无法确定行号时返回不完整标记。原文回填保证引用来自授权快照，引用是否回答了用户的问题仍需验收。生产使用时传入已初始化的 `checkpoint_store`，以便跨父子任务核对模型请求账本。

### 归因与复测

下列命令从 `backend` 目录运行。`--runtime` 读取下文同格式的开发任务清单。每条运行最多为每种策略提供一次观察。投票检查完整基线轨迹、事件和检查点的一致性、工具状态、模型请求账本和恢复根。故障注入、已启用候选的运行、审批拒绝和未知结果排除。每种策略获得至少三个独立组时单独提案。信号代表可优化机会，可能出现在最终成功的任务中。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m app.harness --runtime --db "D:\data\taskmind.db" --groups .\groups.json
.\.venv\Scripts\python.exe -B -X utf8 -m tests.eval.axis_run --review .\output\axes
```

评测使用独立任务验收器复核信号，先固定策略来源，再看选型与独立复核结果。每组正确数和两轮全过数均不得下降。两者持平时要求全链总 Token 至少降低 5%。两组均通过、边界无退步、试验记录完整才进入人工审核。发生清单漂移时禁止复用旧结果。运行记录中 `adaptive_strategy` 是本次选项，`adaptive_hits` 计实际干预次数，`adaptive_signals` 记录观察到的机会。`parent_peak` 为一次运行内父端最大的单次输入 Token。总量来自根账本，包括子模型。

真实模型实验会向官方 DeepSeek API 发送合成任务并产生费用。使用新的输出目录。每项 3 个开发任务，6 个题目各臂重复两遍，2 个边界题各臂一次。共 93 次独立任务，每次整链上限 6 次模型请求。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m tests.eval.axis_run --live .\output\axes
```

## 从 CSV 开发轨迹提出候选

在 `backend` 下使用项目虚拟环境。将允许分析的开发任务列入本机 `groups.json`，同一原始需求的重跑、改写及恢复沿用同一组。使用独立的选型与复核数据。运行编号、组名及故障注入标记由操作者提供。

```json
[
  {"run_id": "run-a", "group": "order-01"},
  {"run_id": "run-b", "group": "order-01"},
  {"run_id": "run-c", "group": "fault-01", "injected": true}
]
```

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m app.harness --db "D:\data\taskmind.db" --groups .\groups.json
```

替换为包含 Trace、Checkpoint、操作凭证和 Artifact 的本地 SQLite 路径。以只读事务逐条读取指定 Run，分析时无模型调用。输出包含组名和恢复根的哈希、枚举状态、模型请求数和预算计量值。哈希可关联同组记录，输出应留在本机。历史记录缺少策略版本、输入凭证、事件或结束状态时，分析器会排除相应记录或计入 `unavailable`。

同一恢复根只计一次，分组或注入标签冲突的根整体排除。相同失败至少出现在三个独立开发组才生成候选，同票优先采用格式提示。策略内容固定，原始轨迹、工具输出、文件名和答案不会进入新提示。

| 观察 | 可提议的策略 | 依据 |
| --- | --- | --- |
| 首写格式偏差 | `csv_line_v1` | 只允许一行 `合计=整数`。核对首写参数、目标文件摘要与版本、输入稳定性和最终状态 |
| 已按要求写对但未派发发布 | `csv_publish_v1` | 用户要求发布、业务值正确、发布检查未通过且没有发布调用，提醒写入后发布一次 |

当首写格式有误且发布明确未生效时，`signal` 保留 `excluded`。独立的 `first_write_issue` 检查写入与发布版本、工具记录、未提交凭证和零副本。允许随后修正一次同一文件。只有合格的首写观察才增加 `first_write.total_format_groups`，永远不会为发布或重试计票。审批拒绝、版本冲突、未知结果、额外工具错误、重复发布、故障注入、恢复及非基线运行均排除在新增观察之外。

## 配对评测

先执行 `python -m pytest tests/offline/harness`。下面两条 `--live` 命令会产生 DeepSeek API 费用，使用项目配置的官方 `deepseek-flash`。接口别名随厂商升级。各提供一个不存在的新输出目录。运行时只接入合成 CSV、读写文件和临时目录内的本地交付物服务。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m tests.eval.adaptive_harness --live .\output\paired
.\.venv\Scripts\python.exe -B -X utf8 -m tests.eval.first_write --live .\output\development
```

- 第一条保留首轮冻结协议。4 个开发任务运行原版。按终态归因提出一个候选，样本不足时固定测试预设对照 `csv_line_v1`。选型和复核各 6 题，每臂每题 3 次，先后顺序交替。另有 2 个输入被替换的故障任务，各臂一次，共 80 次运行。每次上限 6 个模型请求。
- 第二条用 8 个独立新开发任务，对同一条基线轨迹比较终态归因与补充首写观察后的提案。结果写入 `proposal.json`。开发诊断和策略效果分别统计。评测新候选时另设未参与选型或开发的复核题。
- 运行结束后销毁临时工作区和原始 SQLite。实验目录保留清单、策略指纹、工具状态、验收摘要及计量信息。`trial.tokens` 为模型返回的总 Token。首轮 `sample.total_tokens` 和补充开发 `sample.chargeable_tokens` 均表示运行时预算口径，优先使用未缓存输入加输出。超时或文件异常的缺失调用量按未知处理，禁止据此升级策略。

离线复算使用已保存的脱敏摘要，无需请求模型。复算不会重建已销毁的工作区。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m tests.eval.adaptive_harness --review .\output\paired
```

每组须提高三次全过的任务数，或在该数持平时减少总 Token。两组正确交付次数均不得减少。出现错误成功、安全违规、采样缺失、故障处理失败、请求超限或清单漂移时保留基线。`manual_review` 表示可由人工审核。操作人员还应检查实际应用场景、分组表现、误拦及缓存用量。

## 启用与回退

由宿主在构建新 AgentRuntime 前选择版本。例如在同一 PowerShell 会话中设置 `$env:TASKMIND_HARNESS_POLICY = 'csv_line_v1'`，再启动后端。恢复原版时设置 `$env:TASKMIND_HARNESS_POLICY = 'baseline'` 并重启。未知环境变量值回退到原版。集成测试也可显式传入 `AgentRuntime(harness_policy=...)`。

策略仅在确认了输入版本和写入要求的新 CSV 任务中追加用户级提示，计入请求预算，写入、工具失败或强制收尾后停止追加。普通对话、规划、观察模式、断点恢复以及未确认的请求保持原版。发布提示还要求用户明确要求发布。工具清单、审批、预算、验收器和发布流程均由宿主控制。每次运行的 `agent_started` 记录实际策略版本与指纹。
