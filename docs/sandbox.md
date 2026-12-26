# TaskMind 进程执行边界

Windows 下，应用通过 SandboxSupervisor 启动受限 Shell 与本地 stdio MCP。权限审批决定是否允许调用，Windows 进程令牌、访问控制和 Job Object 限制调用能做什么。运行记录中 windows_appcontainer 代表隔离后端，host 代表显式可信的宿主模式。

## 使用范围

- Shell 使用 Windows cmd 内建命令。默认工作目录为空，input_files 指定要复制的工作区文件，最多 32 项、合计 8 MiB。working_directory 相对工作区，输入和输出路径也都从工作区根目录计算。
- output_file 只允许导入一个新的常规文件，最大 8 MiB。宿主在进程正常退出后检查路径、文件类型和摘要，再原子创建。目标必须不存在且父目录已存在。暂存区其他改动随会话结束丢弃。对声明了[交付要求](runtime-verification.md)的任务，导入前核对指定路径和明确的字节内容。
- stdio MCP 支持无网络、无需自定义环境变量的独立原生 exe。发现阶段不加载用户输入。每次授权调用都启动独立会话，重新复制输入，结束后释放目录和身份，MCP 文件不自动回写。对运行库、子进程或外部网络有依赖的服务可能无法启动。系统拒绝不支持的策略，保留原有配置中的显式 host 选项。
- 文件工具、HTTP 与桌面操作仍由各自的授权和校验流程管理。此处的隔离仅覆盖上述进程。其他平台缺少执行后端时继续拒绝隔离请求。

## 添加 MCP 服务

1. 在桌面扩展设置中选择本地独立可执行文件。Windows 新建隔离服务时默认断网，无文件需求选择 none。有输入时指定工作区相对路径，优先使用 read_only。最多 32 项，合计不超过 8 MiB。workspace_write 允许改动本次快照，改动随进程退出丢弃。
2. 检查预检结果再保存。预检只核对配置、路径和当前系统能力。是否能握手、能否完成工具调用分别在服务重启和首次调用后显示。旧配置保留原值。需要改成离线的服务先确认可以断网，再在设置中显式切换。
3. 选择 host 意味着程序将以当前用户权限运行。服务发现会启动该程序，须先核对并确认启动身份，保存后重启服务才能生效。程序、启动参数、环境或绑定的工作区变化后需要重新确认。应用在数据目录单独保存确认记录，导入 mcp.json 无法携带旧授权。

### 执行审批

对需要审批的进程，授权会绑定程序版本、工作目录、参数、文件和网络策略、点名输入文件的内容摘要和输出目标。在同一会话中记住批准后，只有上述条件完全相同才能复用。原有禁止规则继续生效。输入在批准后发生变化时，本次调用会终止，需要用新版本重新发起请求。

内置写文件与沙箱导入共同保护自动加载的配置，例如 .vscode、.idea、.mcp.json、AGENTS.md 和 .env。普通交付请使用独立的文档或数据文件。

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

- 可信启动器在 CreateProcessW 时设置低权限 AppContainer、空网络能力、标准句柄白名单和 Job Object。每次启动独立生成身份，访问权限只授予临时工作目录、临时缓存与所需程序。Windows 自身允许访问的公共资源由系统策略决定。
- Job 上限为 512 MiB、8 个活动进程、120 秒累计用户态 CPU 时间。最后一个 Job 句柄关闭时回收成员。Shell 另设最长 120 秒墙钟时间，标准输出和错误输出各限制 1 MiB。磁盘写入量没有操作系统级配额，8 MiB 仅限导入和导出。
- 导入前核对会话归属、操作标识、正常退出和 Job 活动进程数为零的回执。超时、取消或缺少证据时不导入。宿主重启后检查本应用的临时记录，核对当前用户、目录身份、持有者 PID 和创建时间。活跃会话保留，归属不明的记录留待核实。恢复清理不会重放命令。

在 backend 目录的 Windows 开发者 PowerShell 中使用 MSVC 编译测试夹具后运行以下命令。编译产物保留在临时目录。未指定夹具时会跳过依赖原生测试程序的用例。

```powershell
$env:TASKMIND_TEST_PROBE = Join-Path $env:TEMP "taskmind-sandbox-probe.exe"
cl.exe /nologo /O1 /MT tests/fixtures/sandbox_probe.c /Fe:$env:TASKMIND_TEST_PROBE /Fo:$env:TEMP\taskmind-probe.obj
.\.venv\Scripts\python.exe -m pytest tests/offline/sandbox
```

测试中以同一程序在宿主成功连接的本机回环端口作为网络对照。若系统拒绝创建孙进程，测试单独验证拒绝结果。只有允许创建时才检查两层进程的回收。
