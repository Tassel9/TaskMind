# Harness 版本迭代与递归对照

TaskMind 用本地版本库记录每次提案、父版和配对审核。执行策略默认关闭。实验通过后可作为下一轮提案的执行环境，发布仍由宿主和人工审核控制。本文的命令从 `backend` 目录运行。

## 验证版本流转

```powershell
python -B -m tests.eval.rsi_csv --offline ./runs/csv-demo
python -B -m tests.eval.rsi_csv --review ./runs/csv-demo
```

首次运行使用全新目录。脚本模型在临时目录调用实际工具，模拟 CSV 求和、发布、本地保存、输入替换和发布回执丢失。模型不计费。第二条命令根据保存的记录重建决定。

- [VersionStore](../backend/app/harness/rsi/versions.py) 在 SQLite 中登记策略、父版和元数据，按内容分配版本 ID。分支头含修订号，审核和回退都要求调用者提供最新分支头。
- [配对审核](../backend/app/harness/rsi/review.py) 校验模型、题目、重复次序、运行 ID、费用和阻断标志。边界题逐题不得退步。主集最终正确和无需回读正确均不得减少，两者持平时要求估算费用至少下降 5%。
- [Evolution](../backend/app/harness/rsi/evolution.py) 允许每条分支提交至多两个单参数修改，与同批父版配对。合格版本依次按最终正确、无需回读正确、费用及版本 ID 排序。无合格者保留父版。拒绝和胜出记录进库，全部候选和评分保存在阶段目录。
- `experiment` 和 `fixed` 各自指向实验版本。`approved` 是本地审批记录。宿主调用 `approve` 前检查谱系中的选型及终审，`rollback` 可返回祖先版本。两者都记录操作者和原因。修改记录不会热更新现有 Agent。CSV 演练用 `csv_line_v1` 验证晋级，用 `csv_line_if_publish_v2` 验证仅在明确发布时添加单行要求。

## 长链读取

宿主可在新建运行时时显式传入实验配置。省略 `rsi_policy` 沿用原行为。

```python
from app.agent.runtime import AgentRuntime
from app.harness.rsi.projection import Retention

agent = AgentRuntime(
    registry, tools, provider=provider, model=model,
    adaptive_strategy="baseline",
    rsi_policy=Retention(max_matches=1, context_lines=0),
)
```

用户在本轮明确写出一次 `保留字段：ticket_id`。在裁剪工具回执时，[投影逻辑](../backend/app/harness/rsi/projection.py) 从已读的完整记录中保留匹配行及允许的相邻行，保留原始摘要和工具调用对应关系。每行采用空格或制表符分隔的 `key=value` 形式。匹配超过上限、重复路径、摘要错误等情形沿用原裁剪流程。保留片段受工具预算约束，模型仍需自行判断证据是否充分。

仅普通模式、启用核验的根运行可用，跳过交付核验任务、恢复和子任务。请求必须允许内置 `read_file`。运行结束事件的 `rsi_policy` 记录参数，`rsi_hits` 记录实际发送的不同缩短回执数。完整工具输出和投影片段分开保留。关闭时重建运行时，省略配置即可。

## 运行五组对照

设置好环境变量 `DEEPSEEK_API_KEY` 后，下列标注 `--live` 的命令会请求 DeepSeek 并产生费用，使用独立的新实验目录。模型为官方 `deepseek-flash` 滚动别名，复跑前核对模型映射和计费时段。脚本按北京时间限定空闲时段发起任务。费用为用回执分项估算的人民币金额。

```powershell
python -B -m tests.eval.rsi_search --live ./runs/flash-demo --workers 24
python -B -m tests.eval.rsi_replay ./runs/flash-demo
python -B -m tests.eval.rsi_final ./runs/flash-demo --live --workers 24
python -B -m tests.eval.rsi_replay ./runs/flash-demo --sealed
```

1. [搜索](../backend/tests/eval/rsi_search.py) 先固定任务、协议和关键源码摘要。脚本检查机制后，真实模型读取开发记录。候选只可改变每份回执匹配上限（1–8）或相邻行数（0–2）。[提案校验](../backend/app/harness/rsi/optimizer.py) 约束参数、证据编号和预测，工具只能读取隔离目录中的合成统计。宿主已移除所有候选的覆盖统计表，提案器根据实际看到的逐题记录判断收益。首轮无候选通过时搜索停止。已拒绝的选型反馈可通过同一实验目录下的 `rejected*/first/` 保留，反馈纳入搜索指纹。
2. 手写 H0 经一次选型得到 H1。固定提案器 H0 和继承提案器 H1 分别读取 H1 的相同开发记录，生成 F2 和 R2。两者均修改 H1。用新开发数据重跑时，提案和晋级可能改变。
3. [离线复核](../backend/tests/eval/rsi_replay.py) 校验搜索产物。五个版本固定后，[终审](../backend/tests/eval/rsi_final.py) 每组跑 60 道独立题各三次，另加四个边界任务。完整结果包含 920 次执行。每个已保存的任务按题目、版本和重复次序核对。保留整个实验目录，复核时使用相同源码版本。
4. R2 与 H1 的差距衡量再做一轮的收益，R2 与 F2 的差距衡量继承带来的额外收益。若两个分支选中同一组参数，分支间成绩差异反映相同策略重复运行的波动。合成任务结果适用于这一读取机制。终审命令不会切换产品默认策略。

归档复核使用 `rsi_replay --sealed`。它只读打开原始版本库，在独立临时库重建选型、终审和分支头，遇到缺失的终审事件会失败。原始 `rsi_final --review` 只用于已有完整事件的工作目录，缺失时可能补写终审事件。逐题文件可在恢复执行时复用。若分支已推进但对应的阶段决定尚未写完，先保留工作目录并核对版本历史，搜索程序会拒绝以旧父版本覆盖新分支。

## 固定 H1 的去表实验

为单独检验第二轮，使用同一份已审核的 H1 父版快照、前次被拒候选和 24 条原始开发轨迹。这个专用实验依赖本地 `flash1214` 归档，父版指纹写在[数据生成器](../backend/tests/eval/rsi_blind_data.py)内。归档和新实验目录为同级。新开发题分成 8 批，前 4 批保留自然顺序，后 4 批把相隔两行的记录排在最前。两组权限和回读额度相同。

[提案记录](../backend/tests/eval/rsi_blind_proposals.py)逐请求核对提示，记录可见题号并验证引用。[选型器](../backend/tests/eval/rsi_blind_select.py)让相同参数的候选共享同一次选型评分，保留各自提案和父版的指纹。首批为主比较，其他批次核对提案稳定性。[执行器](../backend/tests/eval/rsi_blind_final.py)独立运行五组，并另测上一轮的两行策略。额外的冲突探针单列。所有配置均与产品发布分开。

在包含上述归档的本地环境中，以下命令仅重建已有结果。去表实验使用独立的[只读复核入口](../backend/tests/eval/rsi_blind_replay.py)，可用 `--selection-only` 只复核选型。旧版含覆盖表的归档须使用对应的源码快照复核。

```powershell
python -B -m tests.eval.rsi_blind_replay ./runs/no-table
```

## 由 Agent 验证反例并修正提案

用 [propose_verified](../backend/app/harness/rsi/verification/__init__.py) 可显式开启反例验证。普通运行和原有单轮提案保持原配置。接口需要模型适配器、已校验的父版开发记录，以及宿主提供的异步 `replay(observation, policy)` 回调。回调返回 [ReplayResult](../backend/app/harness/rsi/verification/tool.py)，绑定开发组、根运行、父版和被测参数。它应采用独立测试环境，不能读取验收集。

1. 运行时记录真正发到模型的 `read_file` 回执。模型调用 `verify_candidate` 时提交单参数改动、成因、预测、风险与 1 至 8 个可见反例。工具无发布权限。
2. 宿主只回放提案引用的丢行且回读的开发题，逐条核对是否恢复了完整依据、消除了回读并保持正确。看不到的编号、重复参数、被拒配置、越界参数均不能进入候选集。
3. 模型根据结果再试，或返回 `{"keep":[1,2]}` 一类的已试编号列表。最多三次模型请求和两次工具调用，回读也占用工具次数。至少一个反例有效且无回放退步才能保留提案。部分修复单独记录。最终仍需独立选型和终审。

[实验入口](../backend/tests/eval/rsi_feedback_search.py)提供普通提案、只返回登记编号、逐例反馈三组。后两者共用第一份模型响应，只有逐例反馈组收到验证结果。示例里的宿主回调使用合成文件、原生工具和脚本模型，验证的是投影效果。[新题评估](../backend/tests/eval/rsi_feedback_eval.py)使用真实模型，每个不同配置只跑一次同题对照。

在已有同级 `flash1214`、`no-table` 和 `feedback` 实验目录的情况下，从 `backend` 离线核对提案、实际请求、选择与封存结果。两个命令都默认离线。新建实验时按顺序向两个命令添加 `--live`，使用新的输出目录并预留模型费用。

```powershell
python -B -m tests.eval.rsi_feedback_search ./runs/feedback
python -B -m tests.eval.rsi_feedback_eval ./runs/feedback
```

## 本地终态与能力树

[验证器](../backend/app/harness/rsi/verification/tool.py)接受单个 JSON 对象，兼容一层标注 json 的完整代码块。上限为整个响应 500 字符。编号必须来自本次检查，按原顺序返回通过或部分通过的配置。重复键、越界或重复编号、混入解释和额外字段均拒绝。最后一次工具额度用完后，[提案适配器](../backend/app/harness/rsi/verification/__init__.py)在收尾请求中重申协议。提前回读和合法空方案仍可使用。

[能力树](../backend/app/harness/rsi/capabilities/__init__.py)参考 [The Trinity §3.5](https://arxiv.org/html/2610.36077v1#S3.SS5)，在原有版本记录之外提供独立的实验配置。父模块导出 Retention。每个子节点分别绑定父模块版本和本地规则摘要。每次更新都在同一验证清单上比较该子节点实际继承的父版与提议的新版。完成数严格提高且无新增冲突直接作答才接收。持平或退步的子节点可跨代继续使用先前版本。模型没有修改版本和提交评分的接口。

[执行模块](../backend/app/harness/rsi/capabilities/execution.py)处理已授权的结构化 SKU 清单。单来源选择证据保留，多个等权来源选择冲突裁决，路由只使用公开请求。每份清单对应一个完整的 read_file 回执。按请求顺序装入各来源的字段摘要，超额整份省略。核验器逐来源检查模型返回的字段值，等权异值需给出冲突证据。缺证据或核验失败时返回 insufficient。普通会话与 approved 指针保持原状。

第五轮的实验目录含预注册方案、代码和任务摘要、逐次请求与响应、继承决定及分题统计。下面的命令在 backend 中离线复核第四轮终态、收尾重发记录以及独立复测。最后一条重建统计表。原始提示下的第一批记录留在 round5 根目录，原始源码摘要和快照分别见 design.json 与 original-tree.zip。

```powershell
$prior = "../../research-20261229/harness-rsi/round4"
$run = "../../research-20261230/harness-rsi/round5"
python -B -m tests.eval.rsi_terminal_local $prior $run
python -B -m tests.eval.rsi_tree $prior "$run/value-only"
python -B -m tests.eval.rsi_tree_report "$run/value-only"
```

上述命令默认不发模型请求。重新采集时使用新的目录并先放入对应的预注册文件，对需要采集的实验入口添加 `--live-local`。本地入口限定回环地址和模型名，记录与输入不匹配时终止。各预算在同题内复用相同请求的响应，统计以独立任务为单位。
