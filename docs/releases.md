# TaskMind 版本与发布

用户可以从 [GitHub Releases](https://github.com/Tassel9/TaskMind/releases/latest) 下载 Windows x64 安装包。在「设置 → 通用」查看已安装版本。安装前请退出客户端。更新保留客户端数据目录，等待提醒时请保持应用运行或最小化。

## 谁决定发布内容

日常改动按[贡献指南](../CONTRIBUTING.md)合入 `dev`，在 [CHANGELOG.md](../CHANGELOG.md) 的 `Unreleased` 记录用户能观察到的变化。`main` 是稳定分支。合并发布 PR 前，检查版本、变更范围、升级兼容性和回退方案。GitHub 为两条分支要求 PR、处理完评审对话并通过 Backend、Desktop、Repository policy 三项检查。

根目录 [VERSION](../VERSION) 是版本号来源。使用三段数字，Git 标签加前缀 `v`。版本检查会核对桌面包、锁文件、后端和更新日志。每个正式版本对应一个稳定分支提交、一个标签和一份 Release。

| 选择 | 使用场景 | 从 0.1.0 升级 |
| --- | --- | --- |
| patch | 修复错误，保持已有用法 | 0.1.1 |
| minor | 增加向后兼容的功能 | 0.2.0 |
| major | 引入不兼容改动，并附迁移说明 | 1.0.0 |

## 从 GitHub 网页发布

1. 确认计划发布的 PR 已合入 `dev`，且 `main` 的最新提交已经同步回 `dev`。
2. 打开 [Prepare version](https://github.com/Tassel9/TaskMind/actions/workflows/prepare-version.yml)，选择 **Run workflow**，运行分支保留 `main`。选择升级类型。说明留空时使用并清空 `Unreleased`。填入自定义说明时，未发布条目保留，适合只发布部分修复。不要填写密钥或个人资料。
3. 在运行摘要点击链接，为自动创建的 `chore/version-vX.Y.Z` 向 `dev` 提交 PR。核对五个版本文件和说明，等检查通过后合并。若集成分支随后新增改动，先将变动补入同一版本说明。
4. 打开 [dev → main](https://github.com/Tassel9/TaskMind/compare/main...dev?expand=1)，创建发布 PR，检查通过后选择 **Create a merge commit**。更新 `VERSION` 会触发 [Publish Windows release](https://github.com/Tassel9/TaskMind/actions/workflows/release.yml)。
5. 流水线在 Windows x64 环境测试并打包，只上传安装包和 `SHA256SUMS.txt`。发布作业复核文件摘要和稳定分支提交后创建草稿，附件就绪再公开。GitHub 自动提供对应标签的源码下载。检查发布页、附件和版本号，再通过 [main → dev](https://github.com/Tassel9/TaskMind/compare/dev...main?expand=1) 合并提交同步历史。

## 构建、失败处理和回退

- [构建程序](../desktop/packaging/build_windows.py) 使用受版本管理的应用源码、桌面构建产物、运行时依赖、固定摘要的嵌入式 Python 与分词数据。安装包不带开发机的环境配置、工作区、聊天库或系统凭据。初版未签名，下载后可对照发布附件中的 SHA-256。
- 版本检查或测试失败时，从对应分支开修复 PR。网络中断且尚未发布时，在最新 `main` 上重新运行发布工作流。若已留下草稿，先检查标签、提交和附件，确认完整后发布。已公开的版本不覆盖、不移动标签。
- 已发布版本出现回归时，保留旧 Release，使用 `hotfix/*` 修复并提升修订号。需要客户端回退时，先备份数据并检查旧版兼容性，再从历史发布页选择安装包。紧急修复合入 `main` 后同步回 `dev`。

## 长会话轨迹的备份与回退

新版继续读取旧版完整保存的事件。新写入的部分终态事件会引用当时的历史前缀。工作区数据库中的引用表和归档表共同保留这些历史，旧版直接打开新库时可能只显示最后一轮。

1. 升级前退出所有访问该工作区的客户端和后端，完整备份每个工作区的数据目录，包括 SQLite 数据库、存在的同名 WAL 文件和托管产物。保留一份未经新版打开的备份。
2. 需要降级时，先保留升级后的完整数据副本。若需单独留存新轨迹，使用新版在本机读取完整事件并保存到私有位置。普通桌面精简回包会省去历史，开发者可通过新版后端的 `SQLiteTraceStore.load_events(run_id)` 读取完整事件。
3. 关闭新版后端，在独立目录还原升级前的备份，再用原版打开。原版看到的是备份时的状态。升级后新增的记录仍保留在新版副本中，恢复前先核对已执行的定时任务与外部操作，避免重复执行。
