# Backend 测试目录

本目录先按“执行语义”区分离线测试与真实模型评测，再在各自目录内按领域组织。

```text
tests/
├── offline/       pytest 默认收集的离线测试
├── fixtures/      多个测试共享的固定夹具与假服务
├── eval/          按需运行的真实模型与 Windows 原生验证
└── eval_legacy/   已冻结的 Eval V1 实现、场景和历史报告
```

## offline

`offline/` 按 Agent、Context、Memory、Task、Computer 等生产领域分组。这里的测试不得调用
真实模型 API 或依赖外部服务，适合本地回归和 CI。

```bash
cd backend
.venv/bin/python -m pytest
.venv/bin/python -m pytest tests/offline/memory
.venv/bin/python -m pytest tests/offline/computer
```

Windows x64 上运行受限 Shell 或隔离 MCP 测试前，先在 `backend` 目录执行 `.\.venv\Scripts\python.exe -m app.sandbox.install_arapuca`。原生测试程序的编译与执行步骤见[沙箱验收](../../docs/sandbox.md#实现与验收)。测试执行期间不会下载引擎。

## fixtures

`fixtures/` 只保存可重复、无副作用的测试夹具，例如 Fake MCP Server 和 Fake Computer
Helper。不要把真实运行数据、临时输出或模型报告放进这里。

## eval_legacy

`eval_legacy/` 是现有 Eval V1 的冻结区，保留 Agent Runtime、Memory 和 Skill Learning
场景及其历史证据。目录名用于明确：它可以继续复现和维护，但不再作为下一代 Eval 设计的
默认落点。

Eval Harness 自检仍属于离线 pytest：

```bash
.venv/bin/python -m pytest tests/eval_legacy/tests
```

真实模型 Eval 必须显式运行，可能产生 API 成本：

```bash
.venv/bin/python -m tests.eval_legacy.run_suite --help
.venv/bin/python -m tests.eval_legacy.run_live --help
.venv/bin/python -m tests.eval_legacy.memory.run_live --help
```

后续重新设计 Eval V2 时使用新的 `tests/eval/`，不要继续向 `eval_legacy/` 堆叠新抽象。

## DeepSeek Flash 实际调用

在 backend 目录运行下面的命令会向官方 DeepSeek API 发送合成任务并产生费用。使用项目当前配置的 `deepseek-flash`，不切换提供商。临时目录中的文件和托管副本会独立回读核验。第二条命令需要按[沙箱文档](../../docs/sandbox.md)编译本仓库测试程序并设置 `TASKMIND_TEST_PROBE`。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m tests.eval.flash_sandbox --live
.\.venv\Scripts\python.exe -B -X utf8 -m tests.eval.flash_sandbox --live --case mcp
.\.venv\Scripts\python.exe -B -X utf8 -m tests.eval.flash_delivery --live
```

第一条覆盖普通发布、沙箱导入发布和审批拒绝。第二条覆盖工具检索与隔离 MCP 调用。这些检查采用固定的合成任务和受限测试审批器，不接入用户已安装的 MCP 或实际桌面操作。

第三条验证 CSV 汇总发布、负数合计且明确不发布、写入后替换输入的故障注入。脚本输出合成文件的写入内容、工具错误和每组用量。完整验收条件见[交付核验](../../docs/runtime-verification.md)。

Windows 可单独运行以下离线验证。脚本创建两个隐藏窗口，在自己的输入框中测试控件重排、免写、追加、密码框和跨窗目标。

~~~powershell
.\.venv\Scripts\python.exe -B -X utf8 -m tests.eval.windows_input
~~~

## 自适应 Harness

三项运行时策略覆盖工具检索、工具回执压缩及双来源只读拆解。用 `python -m tests.eval.axis_run --review <实验目录>` 离线复算。添加 `--runtime` 可让 `python -m app.harness` 从指定开发记录中提取三类候选。实测入口、配对规则及启用条件见[操作说明](../../docs/adaptive-harness.md)。

在 backend 下运行 `python -m pytest tests/offline/harness`，使用固定模型响应验证开发轨迹归因、策略接入、恢复隔离和配对审核。已有实验可用 `python -m tests.eval.adaptive_harness --review <实验目录>` 离线复算。真实模型实验的费用、合成样本、目录要求以及策略启用与回退流程见[自适应 Harness](../../docs/adaptive-harness.md)。
