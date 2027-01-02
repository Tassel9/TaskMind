# TaskMind Server · 多用户自托管

一台服务器可以同时服务多个账号。服务器保存任务、输入版本、草稿、审批、执行记录和交付物。桌面与命令行使用相同账号，退出客户端后已受理的定时任务仍由服务器执行。当前内置一个文本写作 Agent，能读取用户提交的资料，工具权限为空。

默认使用 SQLite 和内置执行器。需要多人共同处理任务时，按[团队与权限](TEAMS.md)分配角色和额度。需要调用电脑上的指定文件时，按[设备授权与恢复](DEVICE.md)配对。拆分执行节点或迁移到 PostgreSQL 时，请先阅读[多节点部署与回退](CLUSTER.md)。

## 1. 初始化

从仓库的 `backend` 目录执行。建议使用 Python 3.12 或 3.13 和独立的操作系统服务账号。数据目录放在源码及同步盘外，仅服务账号可读写。以下 PowerShell 命令在同一终端运行。管理员和普通用户的密码均在终端隐藏输入，长度 12 至 1024 字符。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$Data = Join-Path $HOME "TaskMindServerData"
python -m app.server.governed --data-dir $Data init admin
python -m app.server.governed --data-dir $Data add-user alice
python -m app.server.governed --data-dir $Data add-user bob
```

管理员只能初始化一次。创建和停用账号由能访问服务端数据目录的本机运维人员执行。应用管理员可管理 Agent 版本，读取业务数据时也需要对应工作区的权限。每个账号有独立的随机工作区 ID，客户端无法指定服务器目录。

## 2. 启动与停机

先通过部署环境给服务进程配置一个模型提供商。服务器读取进程环境，与桌面版的密钥管理器和 `backend/.env` 分开。按所选提供商配置下表中的变量，模型 ID 与地址都有默认值。模型会收到任务标题、说明及经授权的附件正文。使用外部服务商可能产生费用。

| `--provider` | 密钥 | 模型 | 地址 |
| --- | --- | --- | --- |
| openai | OPENAI_API_KEY | OPENAI_MODEL | OPENAI_BASE_URL |
| deepseek | DEEPSEEK_API_KEY | DEEPSEEK_MODEL | DEEPSEEK_BASE_URL |
| qwen | QWEN_API_KEY 或 DASHSCOPE_API_KEY | QWEN_MODEL | QWEN_BASE_URL |
| anthropic | ANTHROPIC_API_KEY | ANTHROPIC_MODEL | ANTHROPIC_BASE_URL |

```powershell
python -m app.server.governed --data-dir $Data serve --provider openai
```

默认监听 `127.0.0.1:8765`。省略 `--provider` 可以登录、查询和导出。若已发布的模型配置缺失或不匹配，服务器暂停调度、提交和审批，保留排队任务和待审批草稿。恢复原配置后重启即可继续，审批时限和设备授权期限照常计算。管理员主动停用或发布替代版本会使旧任务失效。按 Ctrl+C 正常停机，一个数据目录只能有一个服务进程。

另一台电脑接入时，使用受信任且与主机名匹配的 TLS 证书，限制防火墙允许的来源。非回环监听必须同时提供证书和私钥，客户端须验证证书。桌面使用受信任的证书链，命令行可附加 `--ca-file`。在另一终端请求 `GET /health`，正常返回 `{"status":"ok"}`。

```powershell
python -m app.server.governed --data-dir $Data serve --provider openai --host 0.0.0.0 --port 8765 --cert fullchain.pem --key server-key.pem
```

旧桌面本地服务 `python -m app.server` 保留原来的个人数据库与启动流程，监听限制在回环地址。请勿将本地服务通过代理对外公开。

## 3. 用桌面或 CLI 完成第一份周报

从仓库 `desktop` 目录运行 `npm ci`、`npm run server`。窗口使用独立的登录入口。可设置 `TASKMIND_SERVER_URL` 预填服务器地址。也可在构建后的 Electron 入口传 `--server`。此窗口不启动本地 Host，断网时保留当前窗口的编辑内容。退出账号会清除该窗口的私有状态。

1. 登录 alice，创建周报任务，写明要求，选择立即执行或指定时间。可以直接填写说明，也可以确认上传一份不超过 8 KiB 的 UTF-8 文本或 CSV。另一种选择是[授权设备读取指定文件](DEVICE.md)。
2. 确认任务已出现后关闭窗口。服务器到时执行，生成的草稿等待本人审批，默认有效期 24 小时。使用服务器副本时原电脑可以离线。指定设备的任务只在授权有效且该设备回传匹配版本后执行。
3. 在另一台已登录的设备打开待审批任务。核对草稿后批准并发布，或拒绝。交付物可以下载到新文件，单次下载上限 8 MiB。执行记录列出输入摘要、版本、操作人、用量和交付编号。
4. 用 bob 登录，提交同名周报。两人的列表、通知、审批和下载相互隔离。需要中止排队或等待设备的任务时在详情取消。

以下等价操作从 `backend` 目录运行。命令行每次登录，执行后注销。将编号替换为上一步输出的实际值。远程连接把 `--url https://server.example.org:8765` 放在子命令前。

```powershell
python -m app.server.governed.client --username alice job.submit 周报 --description "按项目汇总本周进展" --file ./weekly.csv
python -m app.server.governed.client --username alice job.list
python -m app.server.governed.client --username alice job.get 任务编号
python -m app.server.governed.client --username alice job.decide 任务编号 approve
python -m app.server.governed.client --username alice job.audit 任务编号
python -m app.server.governed.client --username alice download 产物编号 ./weekly-report.txt
```

`job.submit` 接受 `--run-at` 指定 Unix 秒，设备方式用 `--grant-id` 替代 `--file`。拒绝用 `job.decide 任务编号 deny`，取消用 `job.cancel 任务编号`。命令行输出请求编号。若提交或审批时丢失响应，先查看任务，再按原参数附加 `--request-key 原请求编号` 重试。同一编号换内容会冲突。同一任务并发批准也只发布一份产物。

SQLite 内置执行模式下的个人空间另提供即时任务接口 `task.create`、`task.plan_accept`、`agent.run`。接受计划后手动执行，直接生成本人可见的文本文件。需要先审阅草稿再发布时使用上面的 `job.*` 流程。桌面服务器窗口展示最近 100 条 `job` 任务。

### 团队协作与断线补读

在桌面服务器窗口创建团队或选择已加入的空间。所有者可设置额度、分配成员、移交任务并查询用量和管理记录。执行者提交，审批人核对后发布。切回个人空间可查看受托设备、撤销授权，或将已发布的文本发给获准的保存设备。服务器管理员在个人空间管理执行节点。

使用 `job.events` 按工作区读取持久事件。初次设置 `after=0`，`limit` 范围为 1 至 200。每项包含 `seq`、`job_id`、`status`、`created_at`。按顺序处理后保存返回的 `cursor`，下次用作 `after`，当 `more` 为真时继续读取。每个空间单独保存游标，重连后可用 `job.get` 查询最新详情。

### 跨端保存写作偏好

桌面新建任务时展开「写作偏好」，可以保存、清空或将偏好填入任务说明。每个账号的私有工作区保存一份，最多 1000 个字符。管理员登录后也只能操作本人的偏好。服务不会自动将偏好附加到模型请求。填入后可编辑，提交时作为任务说明的一部分发送。清空偏好保留已提交任务中的文字和之前的备份。

命令行先查看当前版本号，再用该版本号保存。下例从空偏好开始，保存时在提示后输入一行文本。若其他设备已更新，重新读取后再决定是否覆盖。

~~~powershell
python -m app.server.governed.client --username alice writer.memory.get
python -m app.server.governed.client --username alice writer.memory.set 0
python -m app.server.governed.client --username alice writer.memory.set 1 --clear
~~~

## 4. 管理写作 Agent

首次配置提供商后会发布默认写作版本。管理员可以保存新的指令草稿，检查版本后发布或停用。草稿不影响现行版本。发布替换会使旧版本任务在下一次调度或审批时失效，已有交付仍可查看。退回旧指令时用相同指令新建草稿并重新发布。改变服务器的模型名、提供商或地址后，使用新配置重新建草稿并发布。

```powershell
python -m app.server.governed.client --username admin agent.revisions
python -m app.server.governed.client --username admin agent.draft "根据输入整理事实、风险和下一步，保留数据单位。"
python -m app.server.governed.client --username admin agent.publish 草稿版本号
python -m app.server.governed.client --username admin agent.disable 当前发布版本号
python -m app.server.governed --data-dir $Data disable-user bob
```

停用账号会撤销该用户全部登录。单次登录有效期 12 小时，注销只撤销该会话。服务器在每次请求及 WebSocket 发送前检查身份，空闲连接也会定期复查。已发送给模型的请求可能产生费用。已受理的任务归属账号和工作区，调度和交付会核验执行授权。

## 5. 数据与运行边界

- SQLite 模式下，单进程持有数据目录的独占锁。账号库包含身份、写作偏好、版本、调度状态、草稿及审计。各工作区目录保存任务、设备授权、工作区文件和托管产物。数据库采用 SQLite，备份时保存整个数据目录。详见[备份、恢复与导入](MAINTENANCE.md)。
- 进程中断时，对可能已调用模型的任务保留“待核实”状态，避免自动重复计费。审批后中断会核对唯一交付回执和实际文件。没有提交过的排队任务可继续调度。审批过期、输入不一致、账号停用或版本更换时不再发布。
- 登录使用 `POST /auth/login`，会话查询和注销分别使用 `GET /auth/me`、`POST /auth/logout`。业务请求使用 `POST /rpc` 或 WebSocket `/rpc`，请求头为 `Authorization: Bearer <token>`。服务端按账号和成员资格解析工作区，事件只发给当前工作区连接。桌面注销后不能再沿用旧会话。
- 文本 Agent 没有终端、任意目录访问、邮箱和桌面控制权限。设备操作仅限个人空间已授权的文件。团队共享与执行节点分别配置，扩容前请用实际负载核对模型配额及队列延迟。
