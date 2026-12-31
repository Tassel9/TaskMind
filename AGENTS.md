# TaskMind 仓库约定

修改仓库根目录的 [README.md](README.md) 前，先读 [README 维护 SOP](docs/readme-sop.md)。严格沿用 [TokenPlan](https://github.com/Tassel9/TokenPlan) 的首屏、十章顺序和写法，按 TaskMind 当前实现核对功能、默认配置及运行步骤。量化评测和失败样例放入专题文档，首页保留验证范围和证据链接。完成后按 SOP 检查渲染、链接和涉及的命令。

## 团队开发

- 开始前检查当前分支、工作区差异和[贡献指南](CONTRIBUTING.md)。保留已有改动，按问题拆分提交，避免把无关实验或本地产物带入 PR。
- 日常工作从 `dev` 创建 `feat/*`、`fix/*`、`chore/*`、`docs/*`、`test/*` 或 `refactor/*` 等短分支，PR 目标为 `dev`。稳定版从 `dev` 合入默认分支 `main`。紧急修复从 `main` 创建 `hotfix/*`，合入 `main` 后再发起 `main` 到 `dev` 的同步 PR。
- 两条长分支均通过 PR 合入，禁止强推和删除。合并前确认 Backend、Desktop 和 Repository policy 全部通过。长分支之间使用合并提交，保留共同历史。
- 验证任务用 `test/*`，持续集成按目标分支与文件范围触发。GitHub 在 PR 合并后自动删除临时来源分支。清理存量分支前检查开放的 PR、独有提交和本地工作树，保留尚未整合的工作。
- 修改接口时同步核对两端类型、权限和异常路径。提交前运行相关回归，说明实测结果和未验证范围。用户可见的变化写入 [更新日志](CHANGELOG.md) 的 `Unreleased`，版本交付按[发布指南](docs/releases.md)执行。
- 离线测试使用合成数据和临时目录。源码、截图、测试夹具、日志、PR 和安装包均不得包含真实凭据、私人邮件或个人运行数据。
