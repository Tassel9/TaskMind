# 受托设备的读取、续接与保存

设备执行器是用户在目标电脑上启动的独立进程。它主动连接服务器，操作范围由当前个人账号、设备密钥、用户选定的文件、操作类型和到期时间共同限定。服务器和桌面端只使用授权编号和别名。路径留在设备上。团队空间不提供个人设备操作。

以下命令在 `backend` 目录的项目虚拟环境中执行，示例使用同机服务器和临时测试文件。每次登录都需在终端输入密码。异机访问请在子命令前加 `--url https://server.example.org:8765`，私有 CA 可用 `--ca-file` 指定。选择可以交给服务器及其模型服务商处理的内容，提交任务可能产生费用。

## 读取文件

1. 在设备端指定一个现有 UTF-8 文本。输入需有内容，最多 8 KiB。设备拒绝链接、非普通文件和读取过程中发生的变化。

```powershell
python -m app.server.governed.device --username alice allow --file ./weekly.txt --name 办公电脑 --label 本周汇总 --ttl 900 --ask
```

2. 输入 `YES` 同意本机读取、记录文件版本和摘要。使用 `--ask` 时，每次收到请求后，设备会先询问能否在本机读取，再询问能否把核验后的全文上传给该账号的任务。任一步拒绝都会终止此次授权，正文不会上传。不带 `--ask` 时，先在配对阶段分别批准读取和上传，执行时自动核验该版本。
3. 保留设备窗口。在另一台电脑或终端用同一账号进入个人工作区。桌面新建任务并选择该设备授权，或在 CLI 提交任务。

```powershell
$ReadGrant = Read-Host '设备端打印的读取授权编号'
python -m app.server.governed.client --username alice job.submit '根据附件起草周报' --grant-id $ReadGrant
```

默认每次配对绑定一个任务。添加 `--until` 可以在有效期内将同一个文件版本依次提供给多个任务，每次请求都有独立编号和回执，前一项等待设备时无法重复占用。设备名和文件别名支持中文、字母、数字、空格和 `._()-`，长度 1 至 60。默认有效期 900 秒，上限 3600 秒。定时执行须早于授权到期时间。

## 暂停与续接

需要在关闭设备进程后恢复时，用 `--state` 指定本机私有、尚未创建的专用目录。每个新授权使用不同目录。

```powershell
python -m app.server.governed.device --username alice allow --file ./weekly.txt --name 办公电脑 --label 本周汇总 --ttl 900 --until --ask --state ./read-state
```

等到授权编号出现后，按 Ctrl+C 暂停。依赖该设备的任务会在服务器上等待。使用原账号、服务器、路径及状态目录恢复。恢复读取时再次确认本机许可，按次确认读取和上传，沿用原版本、原请求及原截止时间。

```powershell
python -m app.server.governed.device --username alice resume --file ./weekly.txt --state ./read-state
```

未启用 `--state` 时，Ctrl+C 尝试撤销，设备密钥只留在进程内。进程异常关闭后请从另一台已登录设备撤销旧授权，再重新配对。启用后，目录保存配对凭据、版本和本机路径指纹。Windows 使用当前用户的 DPAPI 保护记录，POSIX 使用仅当前用户可访问的目录。状态目录不保存登录密码、会话令牌和正文。请勿共享、同步或移至其他电脑，核对回执并撤销或到期后可清理。

## 让指定设备接收交付物

1. 在目标设备预选一个不存在的新文件。父目录须已存在。允许的扩展名为 `.txt`、`.md`、`.csv`、`.json`，内容为最多 8 MiB 的 UTF-8 文本。保存始终按次授权。

```powershell
python -m app.server.governed.device --username alice save --file ./weekly-final.txt --name 办公电脑 --label 周报交付 --ttl 900 --state ./save-state
```

2. 用同一账号批准任务并发布。在桌面选择保存设备，或从另一终端发送该交付物的编号。

```powershell
$SaveGrant = Read-Host '目标设备打印的保存授权编号'
$Artifact = Read-Host '已交付任务的 artifact_id'
python -m app.server.governed.device --username alice deliver $SaveGrant $Artifact
```

3. 设备显示产物编号、SHA-256 与本机目标。确认无误后输入 `YES`。设备在下载前和落盘前核验领取权限，校验内容摘要，以独占新建方式写入。已存在的路径、被替换的目标目录、链接及摘要不符的结果均拒绝写入。重复发送相同授权和产物编号会沿用同一请求。
4. 中途暂停后使用 `resume --file ./weekly-final.txt --state ./save-state`。如果文件已写入并留下了本机回执，恢复时重新核对文件身份和内容摘要后补发回执。若刚写入就中断，本机回执也未保存，请先核对文件与交付摘要。设备始终拒绝覆盖已有文件。

## 查看和撤销

```powershell
python -m app.server.governed.device --username alice list
$Grant = Read-Host '要核对的授权编号'
python -m app.server.governed.device --username alice history $Grant
python -m app.server.governed.device --username alice revoke $Grant
```

设备短时掉线时会重试相同领取或回执。服务端按请求编号核对版本、摘要和领取编号。文件内容、修改时间或文件身份改变后需要重新授权。任务取消会关闭对应请求，撤销设备授权会阻止后续领取与新回传。已经传给任务或模型的内容以及已经落盘的文件无法通过撤销收回。设备授权表的临时文本在到期后的后续访问时清理，任务记录及备份按各自保留策略管理。

## 升级和恢复

首次访问旧设备库时，服务端在事务中补充操作类型、授权模式、关联请求及交付字段。旧授权保持单次读取。升级前按[备份与恢复说明](MAINTENANCE.md)停服备份。恢复或回退时使用匹配的程序与备份，所有旧会话和设备授权均须重新建立。
