# TaskMind 进程执行边界

Windows 下，应用通过 SandboxSupervisor 启动受限 Shell 与本地 stdio MCP。权限审批决定是否允许调用，Windows 进程令牌、访问控制和 Job Object 限制调用能做什么。运行记录中 windows_appcontainer 代表隔离后端，host 代表显式可信的宿主模式。

## 使用范围

- Shell 使用 Windows cmd 内建命令。默认工作目录为空，input_files 指定要复制的工作区文件，最多 32 项、合计 8 MiB。working_directory 相对工作区，输入和输出路径也都从工作区根目录计算。
- output_file 只允许导入一个新的常规文件，最大 8 MiB。宿主在进程正常退出后检查路径、文件类型和摘要，再原子创建。目标必须不存在且父目录已存在。暂存区其他改动随会话结束丢弃。对声明了[交付要求](runtime-verification.md)的任务，导入前核对指定路径和明确的字节内容。
- stdio MCP 支持无网络、无需自定义环境变量的独立原生 exe。发现阶段不加载用户输入。每次授权调用都启动独立会话，重新复制输入，结束后释放目录和身份，MCP 文件不自动回写。对运行库、子进程或外部网络有依赖的服务可能无法启动。系统拒绝不支持的策略，保留原有配置中的显式 host 选项。
- 文件工具、HTTP 与桌面操作仍由各自的授权和校验流程管理。此处的隔离仅覆盖上述进程。其他平台缺少执行后端时继续拒绝隔离请求。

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
- 环境检查失败时拒绝执行。出现进程启动失败、异常退出或用户取消时，不导入暂存文件。宿主异常退出若遗留临时文件或配置文件，需由运维检查。

在 backend 目录的 Windows 开发者 PowerShell 中使用 MSVC 编译测试夹具后运行以下命令。编译产物保留在临时目录。未指定夹具时会跳过依赖原生测试程序的用例。

```powershell
$env:TASKMIND_TEST_PROBE = Join-Path $env:TEMP "taskmind-sandbox-probe.exe"
cl.exe /nologo /O1 /MT tests/fixtures/sandbox_probe.c /Fe:$env:TASKMIND_TEST_PROBE /Fo:$env:TEMP\taskmind-probe.obj
.\.venv\Scripts\python.exe -m pytest tests/offline/sandbox
```

测试中以同一程序在宿主成功连接的本机回环端口作为网络对照。若系统拒绝创建孙进程，测试单独验证拒绝结果。只有允许创建时才检查两层进程的回收。
