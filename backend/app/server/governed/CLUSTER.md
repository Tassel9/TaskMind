# 多节点执行与共享存储

控制服务负责身份、工作区、额度、调度、审批和最终交付。独立的文本 Worker 主动连接控制服务，使用本机配置的模型完成推理。Worker 只领取已授权的任务，无法凭节点凭据浏览任务列表、审批或下载产物。接入节点时，运维人员须信任这台机器处理所有被分配给它的团队及个人资料。

| 部署 | 适用场景 | 操作 |
| --- | --- | --- |
| SQLite，内置执行 | 单机和个人使用 | [普通启动](README.md) |
| SQLite，外部执行 | 单控制服务，分离模型负载 | 直接按下文注册节点并启动 |
| PostgreSQL，内置或外部执行 | 共享任务、授权、检查点和文件，切换控制主机 | 先执行存储迁移，再启动服务 |

每个部署同时运行一个控制服务。内置和外部执行都支持 `job.*`。外部执行或 PostgreSQL 模式下关闭旧版 `task.*`、`approval.*` 和 `agent.run`。旧任务计划及其本地文件留作回退，旧交付物仍可查阅和下载。首次切换前先让在途任务结束，并用 [SQLite 备份](MAINTENANCE.md) 保留独立恢复点。下文在各主机的 `backend` 目录执行，按实际安装路径替换变量。

## 1　注册和运行

先按[账号初始化](README.md)建立管理员。控制服务和各节点须配置同一提供商、模型名、API 形式和基地址，各自通过进程环境取得模型密钥。真实调用可能计费。每台 Worker 注册独立编号，凭据文件必须是新文件，放在服务账号的私有目录。

```powershell
$Data = Join-Path $HOME "TaskMindServerData"
$Key = Join-Path $HOME "worker-a.credential"
python -m app.server.governed.worker enroll --data-dir $Data --id node-a --capacity 4 --credential $Key
python -m app.server.governed --data-dir $Data serve --provider openai --external-workers
```

在同一台机器另开终端，或将节点凭据安全送达受托主机。跨机时控制服务须配置 `--host`、`--cert`、`--key`，Worker 使用 HTTPS 根地址，私有 CA 可指定 `--ca-file`。POSIX 凭据必须由运行账号持有并限制为本人可读写。不要把密钥放入源码、请求参数或公共共享目录。

```powershell
$Key = Join-Path $HOME "worker-a.credential"
python -m app.server.governed.worker run --url http://127.0.0.1:8765 --provider openai --credential $Key --slots 4
```

空闲时保留一个轮询位置，有任务时逐个增加执行位置，最高并发取节点注册容量和本机 `--slots` 的较小值。空闲的额外位置自动退出。加机器时重复注册和启动步骤，使用新编号。未启动节点时，已准备好的任务保留在队列。请先用合成任务核对排队时间、失败数量、调用用量和下游服务商限额，再增加容量。控制服务、数据库、模型配额都可能成为上限。

## 2　管理、接管与滚动更新

在桌面以服务器管理员进入个人空间查看执行节点，也可以使用以下命令。暂停领取后等待 `running` 降为 0，再停止和更新对应进程。滚动更新期间保留其他兼容节点。更新完成后启动进程并恢复领取。新旧节点须兼容协议版本 1。停用会撤销节点凭据并使租约失效，重新加入须重新注册。

```powershell
python -m app.server.governed.client --username admin cluster.status
python -m app.server.governed.client --username admin cluster.drain node-a
python -m app.server.governed.client --username admin cluster.resume node-a
python -m app.server.governed.client --username admin cluster.disable node-a
```

控制服务使用服务器时钟，租约为 20 秒，Worker 约每 6.7 秒续期。每次重新领取都会更换凭证，过期或被替换的提交返回 409。节点凭据失效返回 401。领取、开始、检查点和完成分别提交，文件交付由服务端根据审批作出。

| 中断时点 | 恢复行为 |
| --- | --- |
| 已领取，未开始 | 租约到期后重新排队 |
| 已开始，缺少结果 | 转入待核实。先检查模型调用和费用，再决定是否新建任务 |
| 已提交结果检查点 | 另一节点可接续完成，复用相同草稿和用量 |
| 已批准，交付回包丢失 | 复查唯一操作编号、文件摘要及回执，重复批准取得同一份交付物 |

取消运行中的外部任务会阻止后续提交，已经发出的请求仍可能计费。用量来自节点实际回传的结果。发生网络故障时，按模型服务商账单核对未知结果。暂停或撤销成员后重新加入不会复活旧任务的授权。切回内置执行前先处理所有待领取和在租任务。

## 3　离线切换 PostgreSQL

使用受信任的专用 PostgreSQL 17 数据库和专用数据库账号，授予连接、创建私有 schema 和表的权限。数据库连接串通过 `TASKMIND_DATABASE_URL` 注入控制服务和本机维护命令。远程数据库启用证书验证，例如 libpq 的 `sslmode=verify-full`。Worker 不需要数据库连接串。安装本项目后端依赖后，在控制主机增加以下依赖。

```powershell
python -m pip install -r requirements-cluster.txt
python -m app.server.governed.migration --data-dir $Data promote
```

1. 停止控制服务、设备执行器、Worker 和账号维护命令。核对在途外部操作和离线备份。旧 SQLite 目录保留原位。
2. `promote` 创建独立 schema，按依赖顺序迁入用户、成员、任务、额度、审批、事件和版本。文件按内容摘要保存，访问必须匹配工作区回执。原设备授权、会话、服务凭据和节点凭据失效。需要重新登录、签发身份、注册节点和授权设备。运行中的任务转为待核实。
3. 核验通过后才发布 `cluster.json`。保留该文件和数据目录。该文件包含数据库部署标识，连接串另存。连接中断时禁止使用旧 SQLite 继续写入。若发现 `cluster.pending`，保持停机并检查切换记录，核对两个存储后再恢复。失败迁移可能留下未接入的 schema，按私有数据保护。
4. 使用原 `--data-dir` 启动。用两个账号核对列表、审批、导出、审计和下载。控制主机切换时，先停止旧主机所有写入，再将部署标识和受保护的数据目录交给新主机。数据库会检查控制服务的独占锁和代次。切换不提供控制服务的自动选主或无中断保证。

共享模式下，`GET /health` 会核对数据库、控制服务代次和独占锁。存储不可用或当前控制服务已被替换时返回 503。短时失联后，如果原代次仍有效且独占锁可用，控制服务会重新取得锁。已有后继服务时，旧进程停止接受业务读写。先隔离旧进程，再检查在途任务、回执和用量。

共享模式的备份必须覆盖整个专用数据库，包括各设备 schema、版本对象和交付回执，并备份匹配的 `cluster.json` 和运行配置。数据库密钥单独保存。还原历史备份时先隔离旧实例、停止 Worker，核对外部操作、凭据和排队任务。禁止同时启动同一时间点的新旧副本。

回到 SQLite 时，先排空并停服，备份 PostgreSQL，然后选择独立、尚不存在的目录。命令核对表行数、文件及回执，先停用原部署，再发布新目录的账号库。旧目录保留供核对。凭据和授权按上述步骤重新配置。使用新目录重启并核对团队、审批和文件。已停用的 PostgreSQL 部署拒绝继续服务。

```powershell
$New = Join-Path $HOME "TaskMindReturned"
python -m app.server.governed.migration --data-dir $Data demote --target $New
python -m app.server.governed --data-dir $New serve --provider openai
```

## 4　复验

在独立测试环境配置 `TASKMIND_TEST_DATABASE_URL` 后运行 `python -m pytest tests/offline/server -k governed`。集成测试创建独立的临时部署，使用合成用户、临时文件和固定模型响应。请使用可整体回收的测试数据库。未指定测试库时跳过 PostgreSQL 专项。
