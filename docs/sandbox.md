# TaskMind 进程执行边界

Windows 下，TaskMind 通过内置的 [Windows 启动器](../backend/app/sandbox/_win_launch.py)运行受限 Shell 和隔离模式的本地 stdio MCP。安装后端依赖即可使用，无需额外安装沙箱程序。权限审批决定是否允许调用，Windows 进程令牌、访问控制和 Job Object 限制调用能做什么。运行记录中 windows_appcontainer 代表隔离后端，host 代表显式可信的宿主模式。

## 使用范围

- Shell 使用 Windows cmd 内建命令。默认工作目录为空，input_files 指定要复制的工作区文件，最多 32 项、合计 8 MiB。working_directory 相对工作区，输入和输出路径也都从工作区根目录计算。
- output_file 只允许导入一个新的常规文件，最大 8 MiB。宿主在进程正常退出后检查路径、文件类型和摘要，再原子创建。目标必须不存在且父目录已存在。暂存区其他改动随会话结束丢弃。对声明了[交付要求](runtime-verification.md)的任务，导入前核对指定路径和明确的字节内容。
- stdio MCP 支持无网络、无需自定义环境变量的独立原生 exe。发现阶段不加载用户输入。每次授权调用都启动独立会话，重新复制输入，结束后释放目录和身份，MCP 文件不自动回写。对运行库、子进程或外部网络有依赖的服务可能无法启动。系统拒绝不支持的策略，保留原有配置中的显式 host 选项。
- 文件工具、HTTP 与桌面操作仍由各自的授权和校验流程管理。此处的隔离仅覆盖上述进程。其他平台缺少执行后端时继续拒绝隔离请求。

## 宿主代读固定的 JSON 数据源

Windows 默认关闭。适合把一个可信服务的只读数据交给离线脚本。宿主只发送一次 GET，沙箱进程继续断网。与通用 HTTP 工具的审批独立。

1. 在启动宿主前设置 `TASKMIND_SANDBOX_FEED_URL`，例如 `https://data.example.org/v1/items`。使用小写公网域名和固定路径，默认端口 443。地址会出现在工具定义和审批记录中，必须可以公开，禁止包含密钥、用户信息、查询串或片段。无效配置不会启用工具。
2. 默认匿名。如需 Bearer 认证，设置 `TASKMIND_SANDBOX_FEED_AUTH=bearer`。在 Windows 凭据管理器中添加普通凭据。安装版使用 `com.taskmind.desktop.sandbox-feed/<摘要>`，源码版（含 CLI）使用 `com.taskmind.source.sandbox-feed/<摘要>`。用户名可填服务名，密码为专用只读令牌。摘要为完整配置地址的 ASCII 字节的 SHA-256 小写十六进制值。以下命令依次打印安装版和源码版的凭据地址，令牌只在凭据管理器中输入。

   ```powershell
   $digest = python -c "import hashlib, os; print(hashlib.sha256(os.environ['TASKMIND_SANDBOX_FEED_URL'].encode('ascii')).hexdigest())"
   "com.taskmind.desktop.sandbox-feed/$digest"
   "com.taskmind.source.sandbox-feed/$digest"
   ```

3. 重启宿主。调用 `fetch_sandbox_input` 时参数为 `{}`。每次单独审批，包括重复读取。宿主连接已核验的公网 IP，使用原域名验证 TLS 证书。禁止跳转、代理、任意请求头和上传。触发取消、读取失败或缺少所需凭据时不交付副本。
4. 结果为快照清单。传给 `run_shell_command` 的示例参数如下。脚本的输出可以进入对话，请核对脚本及数据范围后再批准。

   ```json
   {"runtime":"python","access":"read_only","resume_snapshot":"<snapshot.id>","command":"import json; print(len(json.load(open('service.json', encoding='utf-8'))))"}
   ```

只接收 200、未压缩、至多 1 MiB 的 UTF-8 JSON 对象或数组。拒绝重复键、常见凭据字段和原令牌回显。服务必须可信，业务敏感字段及经过变换的值无法靠通用过滤精确识别。请求头、响应头和响应正文不会随清单返回。删除凭据可阻止后续认证读取，清除配置并重启可停用入口。已读入的快照随当前任务结束释放。

## 脚本、文件快照和打包

在 Windows 使用 `run_shell_command`。省略新增参数沿用原有行为。选择 `runtime`、`access`、快照或打包选项会要求隔离执行，无法启用时拒绝调用。

- `access=read_only` 让命令只读点名文件副本，临时缓存仍可写，不能导出或保存快照。默认 `workspace_write` 允许修改本次副本，源文件保持不变。
- `runtime=cmd` 使用系统内建命令。`python` 使用 Host 自带的 Python，分别从客户端内置的标准库压缩包或开发环境的 Lib 目录构建精简副本。可使用 csv 和 json，不加载用户目录或第三方包。`node` 使用 Program Files 下 nodejs 目录中的 node.exe，禁止原生扩展。两者都把 command 解释为内联代码，最长 16 KiB。解释器和支持文件会复制到只读目录。受限脚本增加 Windows registryRead 能力，可读取系统为该能力开放的注册表项。网络仍受限，脚本启动失败不会切换到宿主。
- `save_files` 保存本次成功执行后点名的常规文件，返回 `snapshot.id`、文件大小和摘要。下一步用 `resume_snapshot` 取独立副本。对同一 ID 多次取副本即可并行试验或退回旧版本。副本和新输入合计最多 32 份、8 MiB，路径不可重复。每个运行尝试保留最多 16 份快照、合计 32 MiB，存在内存中，结束、暂停退出或重启后释放，子任务不能直接使用。进程和内存状态不会恢复。
- 保存中间文件时省略 output_file。交付多份结果时，使用 `bundle_files` 和一个新的 .zip 输出路径。宿主在进程退出后核验全部指定文件，再一次性导入压缩包，包含目录信息和 ZIP 头的成品上限为 8 MiB。任一输入缺失或取消都会阻止导入。原有目标不会覆盖。

下面两次调用在同一任务中执行。第二次把占位符替换为第一次返回的 snapshot.id。路径使用工作区相对路径及正斜杠。

```json
{"runtime":"python","command":"import csv, json; rows=list(csv.reader(open('data.csv', encoding='utf-8'))); open('count.json','w').write(json.dumps({'rows':len(rows)}))","input_files":["data.csv"],"save_files":["count.json"]}
```

```json
{"runtime":"cmd","command":"type count.json > report.txt","resume_snapshot":"<snapshot.id>","bundle_files":["count.json","report.txt"],"output_file":"report.zip"}
```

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

## 隔离任务的资源预算

每个 Host 进程为受限 Shell、隔离 MCP 发现和调用提供 4 个执行名额，按申请顺序排队，最多等待 64 个。等待中取消会退出队列，运行中取消在清理后释放名额。宿主模式不计入该队列。多开后端各自计数。

每个 Job 的累计写入预算为 64 MiB。启动器每 100 毫秒和结束时读取 Windows Job 的 WriteTransferCount，超过预算后终止 Job 并拒绝导入。该计数包含管道等写入，短时可能超过阈值，稀疏文件、映射写入和磁盘实际占用应另外监控。文件传输仍受原来的 8 MiB 限制。

目录按需设置继承访问权限和低完整性标签，临时目录可修改，程序目录只读可执行。Windows 专项用系统工具生成参照，核对两种权限在已有和新增文件上的继承结果。

## 实现与验收

- 可信启动器在 CreateProcessW 时设置低权限 AppContainer、空网络能力、标准句柄白名单和 Job Object。每次启动独立生成身份，访问权限只授予临时工作目录、临时缓存与所需程序。Windows 自身允许访问的公共资源由系统策略决定。
- Job 上限为 512 MiB、8 个活动进程、120 秒累计用户态 CPU 时间。最后一个 Job 句柄关闭时回收成员。Shell 另设最长 120 秒墙钟时间，标准输出和错误输出各限制 1 MiB。磁盘写入量没有操作系统级配额，8 MiB 仅限导入和导出。
- 导入前核对会话归属、操作标识、正常退出和 Job 活动进程数为零的回执。超时、取消或缺少证据时不导入。宿主重启后检查本应用的临时记录，核对当前用户、目录身份、持有者 PID 和创建时间。活跃会话保留，归属不明的记录留待核实。恢复清理不会重放命令。

在 backend 目录的 Windows 开发者 PowerShell 中使用 MSVC 编译测试夹具后运行以下命令。编译产物保留在临时目录。未指定夹具时会跳过依赖原生测试程序的用例。

```powershell
$env:TASKMIND_TEST_PROBE = Join-Path $env:TEMP "taskmind-sandbox-probe.exe"
cl.exe /nologo /O1 /MT tests/fixtures/sandbox_probe.c /Fe:$env:TASKMIND_TEST_PROBE /Fo:$env:TEMP\taskmind-probe.obj
.\.venv\Scripts\python.exe -m pytest -q -rs -s tests/offline/sandbox/test_windows_sandbox.py `
  tests/offline/sandbox/test_windows_sessions.py tests/offline/extensions/test_isolated_mcp.py `
  tests/offline/extensions/test_mcp_desktop_roundtrip.py tests/offline/extensions/test_extensions_rpc.py `
  tests/offline/verification/test_sandbox_delivery.py tests/offline/sandbox/test_windows_job_tree.py `
  tests/offline/extensions/test_mcp_host_trust.py tests/offline/trace/test_process_events.py
```

网络测试以同一程序在宿主成功连接的本机回环端口作为对照。进程回收分别测量普通用户 Job 和真实 AppContainer。单独复核 [#13](https://github.com/Tassel9/TaskMind/issues/13) 时，保留上面的原生夹具并在 backend 目录运行以下命令。

```powershell
.\.venv\Scripts\python.exe -m pytest -q -rs -s tests/offline/sandbox/test_windows_job_tree.py `
  tests/offline/sandbox/test_windows_sandbox.py::test_abrupt_launcher_death_reaps_all_processes `
  tests/offline/extensions/test_mcp_host_trust.py tests/offline/trace/test_process_events.py
```

### 两层进程回收与宿主信任范围

2026-12-30 在 Windows build 26300、Python 3.13.5 上使用 Zig 0.13.0 编译仓库原生夹具。Windows 组合回归 101 项通过，其中包括上述 20 项专项。全部输入来自测试夹具和临时数据库。

| 环境 | 停止前 | 实测结果 |
| --- | --- | --- |
| 同用户 Job 主动停止 | 父进程派生子进程，两个成员均存活 | 调用生产 `terminate_and_drain`，两个进程均退出，活动计数为 0 |
| 同用户 Job 启动器被强制终止 | 两个成员均存活，启动器持有唯一 Job 句柄 | 启动器用 `TerminateProcess` 终止自身，两个进程的句柄均收到退出信号。Job 句柄已关闭，无法再查询计数 |
| 低权限 AppContainer | 仓库的原生测试程序实际进入隔离环境 | 强制终止启动器后单进程退出。两层测试在创建子进程时收到 Windows 错误 5，该环境下的双进程退出尚未实测 |

[同用户测试](../backend/tests/offline/sandbox/test_windows_job_tree.py)复用内置启动器的 `make_job` 和资源上限。父进程先等候加入 Job 再派生子进程，测试核对两者的 Job 归属、PID 和创建时间，持有两个进程句柄后触发停止。[真实隔离测试](../backend/tests/offline/sandbox/test_windows_sandbox.py)始终沿用生产启动器的 AppContainer 令牌和启动时 Job 绑定。两组独立运行。

[宿主 MCP 测试](../backend/tests/offline/extensions/test_mcp_host_trust.py)固定入口脚本，一组用 `importlib.import_module` 动态导入模块，一组导入本地 Python 包。两组各改动一个依赖文件后重启，服务均返回新版本，原启动签名仍有效。将同一个文件作为显式脚本参数加入签名对照后，文件变更触发签名变化。宿主模式应同时核对依赖来源、锁定版本和安装目录写权限。入口摘要不递归解析依赖或系统加载的 DLL。

[事件与存储测试](../backend/tests/offline/trace/test_process_events.py)将合成标记放入 Shell 和 MCP 的历史行。公开事件回放和新写入的结构化 Trace 隐藏标记，SQLite 旧行原文保留。模型自由文本、内部断点和原始证据也可保留标记。证据按所属会话读取，另一会话按相同 ID 读取为空。分享诊断信息时优先使用核对后的公开事件，单独检查自由文本，避免附带原始数据库。

## 内置沙箱恢复记录

2026-12-30 恢复 [a18c81e 的内置实现](https://github.com/Tassel9/TaskMind/tree/a18c81e3d6471edbf3fc8511dd1c362b6c401ea1/backend/app/sandbox)。Shell 与隔离 MCP 直接使用 Windows AppContainer 和 Job Object。升级时重启已有后端进程，原有审批和 MCP 配置继续生效。此前的[外部引擎试用记录](https://github.com/Tassel9/TaskMind/blob/36ab319a4a8bcf3a7178d9e4a537c7744853cb08/docs/sandbox.md#开源后端迁移记录)保存在历史版本。

[Windows 专项回归](../.github/workflows/windows-sandbox.yml)保留了中文含空格路径的读写测试，以及命令失败时保留错误信息并拒绝导入的测试。恢复时本机 83 项通过，含原生 MCP 重启、回环网络对照和强制终止。后续的[两层进程回收与宿主信任范围](#两层进程回收与宿主信任范围)按运行环境分别列出。
