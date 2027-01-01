# 参与 TaskMind 开发

日常改动从 `dev` 开分支，完成后向 `dev` 提交 Pull Request（PR）。GitHub 默认分支 `main` 保存可发布的稳定版本。创建 PR 时先核对 **base**，GitHub 可能默认选中 `main`。

## 选择分支

| 场景 | 从哪里开始 | PR 方向 |
| --- | --- | --- |
| 新功能、修复、维护 | 最新 `dev` | `feat/*`、`fix/*`、`chore/*` → `dev` |
| 文档、测试、重构 | 最新 `dev` | `docs/*`、`test/*`、`refactor/*` → `dev` |
| 准备版本 | GitHub Actions 根据 `dev` 创建版本分支 | `chore/version-vX.Y.Z` → `dev` |
| 发布稳定版 | 已完成集成验证的 `dev` | `dev` → `main` |
| 紧急修复 | 最新 `main` | `hotfix/*` → `main`，合入后再提 `main` → `dev` |

例如，修复邮件提醒重复投递时，在仓库根目录执行以下命令。示例中 `origin` 指向 TaskMind 主仓库。通过 Fork 贡献时，从上游的 `dev` 创建分支，把分支推送到自己的 Fork。

```powershell
git status --short --branch
git fetch origin
git switch --no-track -c fix/duplicate-mail-reminder origin/dev
```

每个 PR 解决一个问题。先复现问题或写出预期行为，再修改相关模块并补回归用例。提交前用 `git diff --cached` 核对实际提交范围。标题概括用户能观察到的变化，例如 `fix(mandate): 重连后避免重复投递同一条提醒`。

## 代码和数据

- **后端**沿用现有模块边界。RPC 层校验参数与权限，业务逻辑放在对应服务中。新增写操作要说明失败、重试和取消后会留下什么状态。
- **桌面端**在 `desktop/src/api/` 声明类型和请求，在组件中处理等待、失败与重试。变更接口时同步更新后端校验、客户端类型和两端测试。修改 Electron 权限时核对主窗口、审批窗口及普通网页的访问范围。
- 改动涉及持久化格式、默认值或授权范围时，说明**兼容性**，包括旧数据如何读取、升级失败如何恢复。功能入口或行为变化时同步更新使用文档，在 [CHANGELOG.md](CHANGELOG.md) 的 `Unreleased` 下记录用户可见的变化。
- **隐私保护**从测试数据开始。使用合成账号、临时数据库和模拟服务。密钥、授权码、令牌、真实邮件、个人工作区、运行日志和本地研究记录都留在本机。检查截图、异常信息、CI 日志和打包目录。若密钥已公开，立即撤销或轮换，并通知维护者处理泄露范围。

## 测试与提交

按[环境要求](README.md#环境要求)安装 Python 和 Node.js。在仓库根目录运行与改动相关的检查。后端离线测试使用临时数据，无需配置模型密钥。需要联网或产生费用的[评测](backend/tests/README.md)单独执行。

```powershell
Push-Location backend
if (!(Test-Path .\.venv\Scripts\python.exe)) { python -m venv .venv }
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m compileall -q app tests
Pop-Location

Push-Location desktop
npm ci
npm test
npm run typecheck
npm run build
Pop-Location

python tools/version.py check
git diff --check
git diff --cached --check
```

Windows 凭据、系统提醒、安装和升级等平台行为需在对应系统上验证。完成检查和提交后，用 `git push -u origin HEAD` 推送短期工作分支，在 GitHub 创建 PR。写明复现步骤、实际执行的命令、结果和未覆盖范围。模拟结果与真实账号验证分别说明。

`main` 和 `dev` 均通过 PR 合入，禁止强制推送和删除。提交后等待 **Backend**、**Desktop**、**Repository policy** 全部通过。单人维护时无需另一位维护者批准。长分支之间选择 **Create a merge commit**，保留两条分支的共同历史。清理已合并分支时只删除短期工作分支。

## 临时分支的管理

仓库长期保留 `main` 和 `dev`。新建工作分支时，让名称说明改动目的，例如 `test/harness-boundaries`。同一项工作的后续修正推到同一分支。需要协作时尽早向目标分支开草稿 PR，写明待验证项。

- **创建**时，GitHub 仓库规则按前缀放行。常用类型见上表，其他可用前缀见[分支检查程序](tools/repository_policy.py)。测试和核验用 `test/*`，多项改动通过 `dev` 集成。调整前缀时，同步修改检查程序、测试与 GitHub 的 `TaskMind branch prefixes` 规则。
- **验证**时，工作流按 PR 目标分支和变更文件选择测试。需要临时复查时使用手动运行入口，避免将某一条工作分支写入长期工作流。
- **合并**后，GitHub 自动删除本仓库的临时来源分支。受保护的 `main` 和 `dev` 保留。下一项工作从最新基线另开分支。已有本地副本可通过 `git fetch --prune origin` 同步远程引用，未提交的本地修改会保留。
- **整理遗留分支**时，先检查开放的 PR 和独有提交。确认分支顶端提交已经进入目标分支，并在删除前复核其提交号。分支有独有提交或采用过压缩合并时，先与维护者核对内容。涉及本地工作树时另行检查未提交的修改。

## 版本与回退

1. 准备好发布说明后，在 GitHub Actions 运行版本向导，选择版本增量。工作流创建 `chore/version-vX.Y.Z` 并给出 PR 链接。打开链接，核对版本文件、更新日志和目标分支，点击 **Create pull request**，合入 `dev`。
2. 确认 `dev` 的完整差异和检查结果，再发起 `dev` → `main` 的发布 PR。标签、Windows 安装包、校验文件和发布说明按[版本发布指南](docs/releases.md)处理。
3. 发现回归时，在对应分支上创建修复分支，通过 PR 撤销有问题的提交或提交修复，并补上能复现该问题的测试。已发布版本保留原标签与附件，修复用新版本交付。回退涉及数据库或配置变更时，先备份并核实旧版兼容性。
