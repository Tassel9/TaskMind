# TaskMind 进程执行边界

Windows x64 的受限 Shell 和隔离式本地 stdio MCP 共用 [Arapuca v0.2.9](https://github.com/LeGambiArt/arapuca/releases/tag/v0.2.9)。TaskMind 负责审批、输入快照和交付核验，Arapuca 负责启动受限进程。运行记录中的后端名称沿用 `windows_appcontainer`。`host` 代表显式信任的宿主模式，按当前用户权限运行。

## 安装隔离引擎

完成[后端依赖安装](../README.md#本地运行)后，在 `backend` 目录执行一次。已有用户从旧版升级时也需要安装。

```powershell
.\.venv\Scripts\python.exe -m app.sandbox.install_arapuca
```

安装器下载上游 Windows x64 发布包，依次校验 ZIP 和程序的 SHA-256，再原子写入 `%LOCALAPPDATA%\TaskMind\engines\arapuca\0.2.9\arapuca.exe`。重复执行会复用已校验的程序。离线机器可先从发布页取得 `arapuca-windows-x86_64.zip`，将原包放入当前目录后执行以下命令。

```powershell
.\.venv\Scripts\python.exe -m app.sandbox.install_arapuca --archive .\arapuca-windows-x86_64.zip
```

看到 `Arapuca 0.2.9 SHA-256 OK` 后即可使用。程序缺失或摘要不符时，Shell 停止执行，隔离 MCP 预检会提示修复。重新运行安装命令后再试。工具调用期间不会自动下载、搜索 `PATH` 或切换到宿主模式。

## 使用范围

- Shell 使用 Windows cmd 内建命令。默认工作目录为空，input_files 指定要复制的工作区文件，最多 32 项、合计 8 MiB。working_directory 相对工作区，输入和输出路径也都从工作区根目录计算。
- output_file 只允许导入一个新的常规文件，最大 8 MiB。宿主在进程正常退出后检查路径、文件类型和摘要，再原子创建。目标必须不存在且父目录已存在。暂存区其他改动随会话结束丢弃。对声明了[交付要求](runtime-verification.md)的任务，导入前核对指定路径和明确的字节内容。
- stdio MCP 支持无网络、无需自定义环境变量的独立原生 exe。发现阶段不加载用户输入。每次授权调用都启动独立会话，重新复制输入，结束后释放目录和身份，MCP 文件不自动回写。对运行库、子进程或外部网络有依赖的服务可能无法启动。系统拒绝不支持的策略，保留原有配置中的显式 host 选项。
- 文件工具、HTTP 与桌面操作仍由各自的授权和校验流程管理。此处的隔离仅覆盖上述进程。其他平台缺少执行后端时继续拒绝隔离请求。

## 添加 MCP 服务

1. 在桌面扩展设置中选择本地独立可执行文件。Windows 新建隔离服务时默认断网，无文件需求选择 none。有输入时指定工作区相对路径，优先使用 read_only。最多 32 项，合计不超过 8 MiB。workspace_write 允许改动本次快照，改动随进程退出丢弃。
2. 检查预检结果再保存。预检只核对配置、路径和当前系统能力。是否能握手、能否完成工具调用分别在服务重启和首次调用后显示。旧配置保留原值。需要改成离线的服务先确认可以断网，再在设置中显式切换。
3. 选择 host 意味着程序将以当前用户权限运行。服务发现会启动该程序，须先核对并确认启动身份，保存后重启服务才能生效。程序、启动参数、SDK 合并后的启动环境或绑定的工作区变化后需要重新确认。直接指定的常见本地脚本也会核对文件摘要。脚本变更后，确认新版本并重启服务才能继续调用。动态导入和依赖库不在脚本摘要范围内。应用在数据目录单独保存确认记录，导入 mcp.json 无法携带旧授权。

### 执行审批

对需要审批的进程，授权会绑定程序版本、工作目录、参数、文件和网络策略、点名输入文件的内容摘要和输出目标。在同一会话中记住批准后，只有上述条件完全相同才能复用。原有禁止规则继续生效。输入在批准后发生变化时，本次调用会终止，需要用新版本重新发起请求。

内置写文件与沙箱导入共同保护自动加载的配置，例如 .vscode、.idea、.mcp.json、AGENTS.md 和 .env。普通交付请使用独立的文档或数据文件。

隔离 MCP 在启动前和握手完成后检查取消状态。等待握手期间取消任务，会关闭本次会话并停止派发。已发出的外部操作仍需根据回执核实结果。

公开事件和新写入的 Trace 隐藏 Shell 与 MCP 的结构化调用参数、原始输出和错误详情，保留调用标识、成功状态、耗时及可用的证据引用。Shell 还保留退出状态和文件导入回执。模型自由文本、内部断点、原始证据与历史数据库仍可能含敏感信息，分享前需单独检查。

### Shell 调用示例

```json
{
  "command": "type input.txt > result.txt",
  "input_files": ["input.txt"],
  "output_file": "result.txt"
}
```

### 本地 stdio 服务的隔离设置

```json
{
  "sandbox": {
    "filesystem": "read_only",
    "network": "denied",
    "input_files": ["reference.txt"]
  }
}
```

none 不提供工作区输入，read_only 提供只读快照，workspace_write 允许修改本次快照。当前不支持直接挂载额外目录、域名白名单或开放网络。现有 MCP 配置若使用默认 unrestricted 网络，需要先确认服务可以离线运行并明确选择 denied。显式 host 在当前用户权限下执行，不提供文件或网络隔离。

## 实现与验收

- [Arapuca 的 Windows 后端](https://github.com/LeGambiArt/arapuca/blob/v0.2.9/src/platform/windows.rs)创建低权限 AppContainer（LPAC）、配置目录访问权限、禁用网络并启动受限进程。引擎只接收会话快照和必要的程序目录。Windows 公共资源的访问由系统策略决定。
- 引擎的 Job Object 限制内存为 512 MiB、活动进程为 8 个。TaskMind 的外层 Job 管理会话生命周期，累计用户态 CPU 时间上限为 120 秒，监控进程退出时关闭最后一个句柄并回收成员。Shell 另设最长 120 秒墙钟时间，标准输出和错误输出各限制 1 MiB。磁盘写入量没有系统级配额。
- 启动前再次校验引擎的会话副本，导入前核对会话归属、引擎摘要、操作标识、零退出码和子进程清空回执。超时、取消或缺少证据时拒绝导入。重启后只清理归属可核验的遗留会话，保留活跃或归属不明的记录，清理时不重放命令。

安装引擎和开发依赖后，在 `backend` 目录打开 Windows 开发者 PowerShell，用 MSVC 编译测试程序。未指定 `TASKMIND_TEST_PROBE` 时，依赖该程序的用例会跳过。

```powershell
$env:TASKMIND_TEST_PROBE = Join-Path $env:TEMP "taskmind-sandbox-probe.exe"
cl.exe /nologo /O1 /MT tests/fixtures/sandbox_probe.c /Fe:$env:TASKMIND_TEST_PROBE /Fo:$env:TEMP\taskmind-probe.obj
.\.venv\Scripts\python.exe -m pytest -q -rs -s tests/offline/sandbox/test_arapuca.py `
  tests/offline/sandbox/test_windows_sandbox.py tests/offline/sandbox/test_windows_sessions.py `
  tests/offline/extensions/test_isolated_mcp.py tests/offline/extensions/test_mcp_desktop_roundtrip.py `
  tests/offline/extensions/test_extensions_rpc.py tests/offline/verification/test_sandbox_delivery.py
```

## 开源后端迁移记录

2026-12-30 从 [a18c81e](https://github.com/Tassel9/TaskMind/commit/a18c81e3d6471edbf3fc8511dd1c362b6c401ea1) 迁移至 [Arapuca 适配器](https://github.com/Tassel9/TaskMind/commit/308b1d97fdc66845fba596aa5a78e93d19799706)。移除了 TaskMind 自行创建隔离身份、授予目录权限和启动受限进程的代码。选用上游 CLI 是为了让 Shell 和需要双向标准流的 MCP 共用一套隔离实现。原有配置字段保持兼容。

[上游版本](https://github.com/LeGambiArt/arapuca/tree/2ec2daa224018418cf10e1aa46c989cbebc746b1)采用 [Apache-2.0](https://github.com/LeGambiArt/arapuca/blob/v0.2.9/LICENSE)。仓库只保存[固定版本、下载地址与摘要](../backend/app/sandbox/arapuca.py)，二进制文件按用户安装。

| 核验项 | 实测结果 |
| --- | --- |
| 安装与完整性 | 在线安装、离线 ZIP 和重复安装通过。损坏包、缺失程序、同尺寸篡改及启动前替换会话副本均被拒绝。 |
| Windows x64 定向回归 | 本机和 [GitHub Windows 运行器](https://github.com/Tassel9/TaskMind/actions/runs/52672223506)各通过 89 项。宿主可连接的回环端口在隔离进程中被拒绝。原生 MCP 连续两次启动并返回 `pong`。中文带空格路径、只读快照、取消和失败后禁止导入均通过。 |
| Windows 全量离线回归 | Python 3.12 下 2,119 项通过、3 项跳过、4 项失败。与迁移前逐项对照，原有通过项全部通过。4 项均为本机缺少符号链接权限（WinError 1314），涉及 Skills 3 项和任务存储 1 项。 |
| [Ubuntu 与桌面端回归](https://github.com/Tassel9/TaskMind/actions/runs/52672223280) | 后端 2,084 项通过、42 项跳过，桌面端 365 项通过。静态检查、类型检查和构建通过。 |
| 强制终止 | 已核实受限进程退出。两台机器在创建孙进程时均返回拒绝访问（错误 5），两层进程回收继续由 [#13](https://github.com/Tassel9/TaskMind/issues/13) 跟踪。 |

[Windows 专项工作流](../.github/workflows/windows-sandbox.yml)在相关代码变更时编译测试程序，记录系统是否允许创建孙进程。每次升级需一起核对上游参数、进程退出行为、异常清理时的身份命名和发布包摘要，再复跑上表用例。
