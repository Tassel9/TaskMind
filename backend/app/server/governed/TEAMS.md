# 团队工作区与授权

每个账号保留个人空间。加入团队后，用户从桌面选择要处理的空间。团队成员能看到该团队的任务、附件处理结果、完整草稿、审批记录及交付物。个人任务、写作偏好和设备授权留在个人空间。上传附件前，请确认团队成员都可以查看任务内容和生成结果。

## 建立一个团队

1. 按[服务器使用说明](README.md)创建账号。以团队创建人的个人账号登录，调用 `team.create`。每个普通账号都可以创建团队。
2. 从返回的 `team.workspace_id` 取得工作区编号。后续 HTTP 请求、下载和 WebSocket 握手均携带 `Authorization: Bearer <token>` 和 `X-TaskMind-Workspace: <workspace_id>`。切换工作区时重连 WebSocket。个人账号省略工作区头会选择个人空间。
3. 在选定团队中调用 `team.set_member`，按服务器用户名添加成员。让执行者在同一团队提交 `job.submit`，审批人通过 `job.get` 核对草稿，再用 `job.decide` 批准或拒绝。
4. 用 `job.audit` 核对执行账号、版本、审批人和产物编号。团队管理员可用 `team.audit` 查看管理记录与用量。

例如，以下请求体按顺序发往 `POST /rpc`。后两次请求使用团队工作区头。

```json
{"jsonrpc":"2.0","id":1,"method":"team.create","params":{"organization":"示例组织","name":"项目组","quota":100}}
```

```json
{"jsonrpc":"2.0","id":2,"method":"team.set_member","params":{"username":"alice","role":"runner"}}
```

```json
{"jsonrpc":"2.0","id":3,"method":"team.set_member","params":{"username":"bob","role":"approver"}}
```

组织创建人可在 `team.create` 中传入已有的 `organization_id`，让多个工作区归属同一组织。创建新组织时用 `organization` 指定名称，省略时沿用团队名。组织归属与团队授权独立，每个工作区都要分别加入。`team.list` 返回当前账号已加入的团队、角色、组织编号、组织名称、额度和当日用量。

## 在命令行操作

以下 PowerShell 命令从 `backend` 目录运行。假设本机服务已有 `admin`、`alice` 和 `bob` 三个账号，团队创建人使用 `admin`。将全局参数 `--username`、`--workspace` 放在命令名前。连接远程服务器时在命令名前加入 `--url https://主机名` 和适用的 `--ca-file`。

```powershell
$Team = python -m app.server.governed.client --username admin team.create "项目组" --organization "示例组织" --quota 100 | ConvertFrom-Json
$Space = $Team.team.workspace_id
python -m app.server.governed.client --username admin --workspace $Space team.set_member alice runner
python -m app.server.governed.client --username admin --workspace $Space team.set_member bob approver
python -m app.server.governed.client --username alice --workspace $Space job.submit "周报"
python -m app.server.governed.client --username bob --workspace $Space job.events --after 0 --limit 100
python -m app.server.governed.client --username admin --workspace $Space team.audit --offset 0 --limit 50
```

用 `team.list` 重新查询团队编号。`job.events` 返回 `cursor` 与 `more`，续读时将上次游标传给 `--after`。`watch` 用于实时订阅当前工作区的事件。

## 权限

| 角色 | 任务、草稿、交付物和单任务审计 | 提交 | 审批 | 取消 | 管理 |
| --- | --- | --- | --- | --- | --- |
| 所有者 `owner` | 查看 | 可以 | 可以 | 团队任务 | 全部，包括额度、任免管理员及移交所有权 |
| 管理员 `admin` | 查看 | 无 | 无 | 团队任务 | 管理普通成员、服务身份、移交排队任务和查询管理审计 |
| 执行者 `runner` | 查看 | 可以 | 无 | 自己负责的任务 | 无 |
| 审批人 `approver` | 查看 | 无 | 可以 | 无 | 无 |
| 查看者 `viewer` | 查看 | 无 | 无 | 无 | 无 |

服务器管理员进入团队也使用表中的角色。Agent 发布、执行节点配置等服务器级管理操作在个人空间按服务器管理员身份执行。团队使用服务器已发布的写作 Agent，模型凭据由部署方保管。团队任务支持明确上传的 UTF-8 文本附件，大小上限为 8192 字节。受托设备继续绑定个人空间。

## 成员和移交

| 方法 | 参数与结果 |
| --- | --- |
| `team.members` | 空参数，返回成员的账号、角色、停用状态和服务身份有效期 |
| `team.set_member` | `username` 和 `role`。添加或调整成员，角色可选 `admin`、`runner`、`approver`、`viewer` |
| `team.remove` | `username`。移除普通账号在本工作区的成员资格 |
| `team.transfer` | `username`。将团队所有权交给当前有效的人类成员，原所有者变为管理员 |
| `team.transfer_job` | `job_id` 和 `username`。将 `queued` 任务移交给具备运行权限的当前成员或有效服务身份 |
| `team.quota` | `quota`。所有者调整当日任务上限，范围为 0 至 2147483647 |

成员离开或角色变更会使原授权失效。服务器在领取、回传、审批发布等环节复查授权。移除后重新加入、切换角色后再切回，均需重新授权旧任务。仍在排队的任务可以显式移交。已经交给外部模型的输入无法撤回，可能已产生费用。

凭据无效返回 HTTP 401，账号有效但缺少所选团队权限返回 HTTP 403。已连接的旧会话会失效。角色无权执行某项操作时，RPC 返回业务错误。收到断线或超时后先刷新成员、任务或审计记录，再决定是否重新操作。

## 服务身份

所有者或管理员调用 `team.service_create`，传 `name` 和可选的 `ttl_seconds`。名称长 1 至 48 个字符，默认有效期 86400 秒，可选范围为 60 至 2592000 秒。服务器返回 `username`、`user_id`、`workspace_id`、`expires_at` 和一次性展示的 `token`。

自动化使用该令牌作为 Bearer 凭据，始终绑定创建它的团队，角色固定为执行者。它可以读取团队任务和交付物。将令牌直接保存在受限的凭据文件或密钥管理器，避免写入命令历史和日志。服务身份无需密码登录。所有者或管理员可用 `team.service_revoke` 和创建时返回的完整 `username` 撤销身份。注销、到期、恢复快照或切换数据库后，已失效的服务凭据需要重新签发，并明确移交仍可处理的排队任务。

命令行通过 `--output` 保存服务凭据。指定一个受限目录中的新文件，现有文件会被保留。Windows 上新文件的访问控制列表只授予当前用户权限，POSIX 上使用 `0600`。写入失败时客户端会尝试撤销刚创建的服务身份。若请求中断或未能确认撤销，请先用 `team.members` 核对，再决定是否重新签发。

```powershell
$Credential = Join-Path $HOME "taskmind-scheduler.token"
$Service = python -m app.server.governed.client --username admin --workspace $Space team.service_create scheduler --ttl-seconds 3600 --output $Credential | ConvertFrom-Json
python -m app.server.governed.client --service-token-file $Credential job.list
python -m app.server.governed.client --username admin --workspace $Space team.service_revoke $Service.username
```

## 额度和审计

- 额度按 UTC 自然日计算，默认为每团队每天 1000 个新任务，设为 0 暂停新提交。定时任务按受理日计数。提交与记账在同一事务中完成。
- 客户端重试 `job.submit` 或 `job.decide` 时，使用原账号、工作区、请求内容和同一个 `request_key`。重复请求、恢复同一任务和移交不重复计数。移交后原提交人的旧请求键不能重新创建任务。取消、失败和过期保留计数。用新键重新提交会形成新的任务。
- `team.audit` 返回 `quota`、`used`、`usage` 和 `events`。`usage` 按当日原提交人和当前任务状态分组，包含任务数 `jobs` 和已记录的 `tokens`。模型未返回用量时，汇总值无法覆盖实际账单。`events` 记录时间、操作者、操作、对象和变更值。可传 `limit` 和 `offset` 分页，默认最近 100 条，每页最多 200 条。管理审计不保存任务正文、令牌或密码。
- `job.events` 提供按工作区补读的事件流，`job.audit` 可查询单个任务的执行记录。
