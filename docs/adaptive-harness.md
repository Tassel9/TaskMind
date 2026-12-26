# 自适应 Harness

TaskMind 使用已核验的执行轨迹给出局部提示策略建议。当前支持用户明确确认的 CSV 整数求和与报告发布。默认策略为 `baseline`。离线分析和配对评测均不会修改运行中的 Agent。

## 从开发轨迹提出候选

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
