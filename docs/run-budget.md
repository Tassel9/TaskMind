# 执行链的调用预算与用量回执

桌面用量面板把两个范围分开。Run Budget 跟踪本次执行、恢复链和嵌套委派共同占用的调用次数与已确认预算 Token。Provider Total 汇总当前 Run 的模型、摘要和 Post-Run 回执。查看父子 Run 或多次恢复时，每个 Run 的 Provider Total 可以分别查看，执行链总账只计算一次。

## 调用怎样计入预算

文件和邮件的条件跟进直接核对授权对象，不发起模型请求。查证、重查和提醒分别计入[跨委托共享额度](personal-agent.md#核对与提醒额度)。开启[日常偏好](daily-preferences.md#数据和模型调用)后，主回答前的分类和匹配可能额外调用模型。

- 主循环、摘要生成和摘要重试在请求前预留名额。嵌套调用继承外层预算，并同时受本地配置约束。每个等待中的上级保留一次收尾机会。上限为两次且父任务已用一次时，子任务在派发前因 `parent_reserve` 停止，父任务保留最后一次调用。
- 在启用检查点时，SQLite 的 `model_requests` 按恢复根 ID 记录计量。每个请求记录请求 ID、发起方、所属 Run、请求类型、尝试时间及用量回执。写入预留记录与检查预算在同一事务内完成。没有检查点时，同进程嵌套执行共享内存计数。
- 收到响应后按未缓存输入加输出结算。缺少缓存细分时按全部输入加输出计，只有总数时按总数计。Token 上限根据已有回执决定下一次请求是否放行。已派发请求的最终 Token 数可能使累计值超过阈值。
- 请求超时、取消或进程退出时，未结算的名额保持占用，Token 记为待确认。暂停后在新 Run 恢复会读取同一执行链的已有记录。迟到的回执绑定原请求，停止后的模型文本与工具调用会被丢弃。删除会话的检查点会同步删除其预算记录。
- 计量单位为一次主模型适配器调用或一次摘要尝试。适配器内部的传输重试和独立 Post-Run 工作不占用该调用额度。当前未启用通用后台委派调度器。

## 如何查证

`trace.get` 的 `usage.execution_budget` 提供 `model_calls`、`chargeable_tokens` 与 `unknown_requests`。没有执行链记录时返回空值。旧版 Trace 存在终态总数但缺少单次摘要记录时，已知差额归入 `usage.unattributed`，界面显示“来源待核实”。新版摘要在触发预算早停时也会写入 `summary_usage`。历史数据中缺失的请求无法追溯到具体调用。

在 `backend` 目录执行 `.\.venv\Scripts\python.exe -m pytest -q tests/offline/run/test_shared_budget.py tests/offline/run/test_run_usage.py tests/offline/server/test_agent_server.py::test_trace_get`，可复验预算、取消、迟到回执、恢复、早停和 RPC 的口径。桌面端运行 `npm run test -- src/components/UsageInspector.test.tsx`。
