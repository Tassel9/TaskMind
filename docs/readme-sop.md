# TaskMind README 维护 SOP

每次修改仓库根目录的 [README.md](../README.md)，沿用 [TokenPlan 首页](https://github.com/Tassel9/TokenPlan) 的版式、章节顺序和中文叙述方式。首次对照的[原文快照](https://github.com/Tassel9/TokenPlan/blob/be6cf680e8d16670ffcb348d33427d0ef0787f83/README.md)可用于复核。项目名称、功能、截图、依赖和结论以 TaskMind 当前版本为准。

## 1. 先核实这次改动

1. 从仓库根目录查看 `git status --short` 和 `git diff HEAD -- README.md`。保留已有改动，确认本次会影响哪些用户操作、默认值、截图或启动步骤。
2. 对照 TokenPlan 默认分支的 README。大改版时逐段比较首屏、标题、图表和代码块。常规更新把内容放回对应章节，保持其余结构稳定。
3. 按下表找到依据。区分默认可用、需开启、模拟验证和后续设计。若依赖尚未提交的功能或文档，发布前核对它们是否随同一版本交付。

| 改动 | 优先核对 |
| :--- | :--- |
| 版本、运行命令和依赖 | [后端依赖](../backend/requirements.txt)、[桌面端脚本](../desktop/package.json)、[CI](../.github/workflows/ci.yml)、[模型配置](../backend/app/models/config.py) |
| 界面、操作与截图 | [桌面端源码](../desktop/src/)、[演示图片](images/)、[工作区指南](workspace-guide.md) |
| 时序、权限与状态 | [会话服务](../backend/app/conversation/service.py)、[运行管理](../backend/app/run/manager.py)、[交付核验](runtime-verification.md)、[沙箱](sandbox.md) |
| 实验或性能结论 | [评测记录](evaluation-results.md)、对应版本的原始报告和[测试入口](../backend/tests/README.md) |

## 2. 按固定版式更新

首屏用 `<div align="center">` 包住 `<h2>TaskMind 个人智能助理</h2>`、一排六枚 `flat-square` 徽章和两个简介段落。第一段点明用户与产品定位，用 `<strong>` 标出核心角色。第二段用一两句话讲清从交代任务到拿到结果的过程。首屏结束后直接进入第一个问题。

徽章依次为 GitHub Stars、Python、FastAPI、React、LLM 和 Agent。Stars 链接到本仓库的 stargazers。技术徽章沿用蓝、绿、浅蓝、靛蓝、深灰配色，并跟随依赖文件更新版本。

| 顺序 | 二级标题 | 写法与检查重点 |
| :---: | :--- | :--- |
| 1 | 项目解决什么问题 | 从一个具体工作场景切入，列出用户要解决的几个问题，结尾说明当前能做到哪一步。 |
| 2 | 项目预览 | 同一任务用三组「**加粗场景名** → 截图 → 简短说明」串起输入、确认和结果。三张图直接展示，注明演示数据来源。 |
| 3 | 请求处理主线 | 用 Mermaid `sequenceDiagram` 和 `autonumber`，从用户发起写到界面返回。用 `alt`、`opt` 或 `loop` 表示实际分支，图后解释决定结果的状态。 |
| 4 | 核心能力 | 每项用一个 emoji 加三级标题。先讲用途，接着用「短标签 — 具体机制」列出关键行为、开关与权限，末尾链接专题说明。 |
| 5 | 组件职责 | 两列表格「组件 / 职责」。一行说清一个组件负责什么，名称与时序图、代码一致。 |
| 6 | 评测与证据边界 | 说明测了什么、如何验证、适用于哪些条件。首页不列评测分数。指标、成本、样本量、失败案例和原始链接保留在专题文档。 |
| 7 | 技术栈 | 三列表格「层次 / 技术 / 用途」，列出实际使用的组件及其作用。 |
| 8 | 本地运行 | 先列「组件 / 要求 / 说明」，再按编号给出 PowerShell 命令。写明工作目录、终端切换、预期结果和独立 CLI 入口。 |
| 9 | 目录结构 | 用 `text` 代码块给出带中文注释的目录树，标明运行时创建的目录。 |
| 10 | 本地回归 | 给出可复现的离线命令、覆盖范围和必要的平台条件。需要 API 的评测单列链接与费用提示。 |

### 增量修改示例

如果新增一种交付检查，先在「核心能力」补一句它能核对什么、需要哪项授权、证据不足时显示什么。若改变了用户操作，同步改「项目预览」和「本地运行」。若改变了工具调用顺序，同步改时序图。测试方法写在「评测与证据边界」，实测数字与失败样例更新到对应报告。

## 3. 交付前检查

在仓库根目录运行以下 PowerShell 命令，检查章节顺序、版式和改动范围。需要重新读取在线原文时，可以用 `gh api repos/Tassel9/TokenPlan/readme -H 'Accept: application/vnd.github.raw+json'`。

```powershell
$readme = Get-Content -LiteralPath README.md -Raw -Encoding utf8
$expected = '项目解决什么问题|项目预览|请求处理主线|核心能力|组件职责|评测与证据边界|技术栈|本地运行|目录结构|本地回归'
$headings = [regex]::Matches($readme, '(?m)^## ([^\r\n]+)') | ForEach-Object { $_.Groups[1].Value }
if (($headings -join '|') -cne $expected) { throw '检查 README 二级标题和顺序' }
if ([regex]::Matches($readme, 'style=flat-square').Count -ne 6) { throw '检查首屏徽章' }
if ([regex]::Matches($readme, '(?m)^!\[').Count -ne 3) { throw '检查三张预览图' }
if ($readme -notmatch 'sequenceDiagram\s+autonumber') { throw '检查 Mermaid 时序图' }
git diff --check
git status --short
```

- [ ] 在支持 GitHub Markdown 的预览中查看首屏、三张图、时序图和表格，确认徽章可读、代码块完整、截图无私密信息。
- [ ] 打开相对链接并检查反向引用。保留 `#快速开始` 和 `#第一个任务` 等已有跳转入口，或同步更新引用它们的文档。
- [ ] 新文档和截图能被 Git 跟踪。`docs/` 使用[公开文件白名单](../.gitignore)，新增文件逐项确认，避免带入本机配置或原始数据。
- [ ] 核实默认开关、界面文字和平台要求。按改动范围复验命令，记录实际执行的测试、环境和未验证项。
- [ ] 对照旧版确认操作步骤、实验结果和证据在迁移后仍可找到。交付时列出变更文件、验证结果与发布状态。
