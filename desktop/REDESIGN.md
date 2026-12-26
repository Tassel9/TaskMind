# TaskMind 桌面工作区

打开应用即可输入任务。侧栏保留会话和常用入口，正文显示当前进度、回复和交付结果。需要排查细节时，再打开执行记录。

[工作区预览](../docs/images/taskmind-workspace.png) · [销售表任务](../README.md#第一个任务) · [Issue #16](https://github.com/Tassel9/TaskMind/issues/16)

## 从草稿到交付

本次重构参考了 DeepSeek Harness 的单侧栏和中央输入区。TaskMind 以任务为单位展示步骤、断点和交付核验，桌面端沿用现有 Python Host、RPC、权限和本地数据格式。

| 场景 | 操作和反馈 |
| --- | --- |
| 开始 | 新任务和已有空会话使用相同的输入区。「汇总表格」「排查日志」「整理文件」只填入草稿。Enter 发送，Shift+Enter 换行，Ctrl+K 打开快捷命令 |
| 确认 | 在普通模式下核对[文件、列名和发布要求](../docs/images/taskmind-review.png)。需要重算 CSV 时，点击「授权读取并发送」。规划模式先做只读调查，接受计划后用普通模式发送执行指令 |
| 执行 | 展开进度查看任务步骤、最近操作和耗时。沙箱审批留在会话，桌面操作通过独立浮窗审批。模型调用、工具次数和用量在「执行详情」中查看 |
| 暂停或取消 | 点击输入框的暂停按钮保留断点。需要结束运行时，在「更多运行操作」里选择「取消运行」并确认 |
| 恢复 | 中断后点击「从断点继续」，保留原运行并创建后继运行。等待回执时阻止重复恢复。对结果未知的发布，先查证已发生的操作 |
| 交付 | [文件卡片](../docs/images/taskmind-delivery.png)显示路径、核验结果和回执。匹配的发布副本按交付物 ID 去重。只有核验通过且存在副本 ID，才显示「下载已核实副本」 |

![订单接口排查中断时展开任务步骤，右侧显示最近活动](../docs/images/taskmind-workspace-recovery.png)

**运行状态与交付结论分别显示。** `completed` 表示本轮执行结束。启用核验时，卡片显示「交付已核实」「交付要求未满足」或「交付待核实」。没有核验报告时显示「运行结束 · 未启用核验」。明确选择「不发布」时，保留这项约束，工作区文件和托管副本分别核对。

## 导航与状态

- [App](src/App.tsx) 管理选中会话、页面、运行详情和会话草稿。[侧栏](src/components/Sidebar.tsx) 将执行历史、待审批和交付物放在常用入口。「更多工具」下有自动化、长期记忆和电脑控制。设置和连接状态固定在底部。
- [会话列表](src/components/ConversationList.tsx) 沿用 `taskmind.pinnedConversations` 保存置顶会话。按标题搜索已加载的会话，默认最多 50 条。重命名和删除使用原有 RPC，删除需要二次确认。
- [发送逻辑](src/pages/useChatSubmission.ts) 在首次确认后创建会话。已有会话直接复用 ID。草稿、执行模式和发送失败时的核验选项保存在当前应用内存中。重试前可以再次检查读取范围。切换页面和会话不会自动重发。
- [聊天页](src/pages/ChatPage.tsx) 用会话和运行 ID 区分回执。重连时重新读取会话、运行和任务。旧的执行中快照不能覆盖已到达的终态。用户上滚时暂停自动跟随。
- [执行详情](src/components/RunActivity.tsx) 提供「过程」「上下文」「用量」。[执行历史](src/pages/RunsPage.tsx) 可以打开[完整记录](src/pages/RunDetailPage.tsx)，查看断点前后的运行关系并返回所属会话。
- [交付凭证](src/components/DeliveryEvidence.tsx) 与[交付物页面](src/pages/ArtifactsPage.tsx) 区分已登记和已核实的副本。审批分流见[路由规则](src/approval/computerApproval.ts)和[独立浮窗](src/components/ApprovalFloatingWindow.tsx)。

## 视觉和窗口

<img src="design/taskmind-mark.svg" alt="TaskMind 叠页对勾" width="48" height="48">

首页、侧栏和回复署名共用叠页对勾标志，分别采用 48、26 和 20 px。颜色和控件尺寸见 [theme.css](src/theme.css)，导航和会话布局见 [navigation.css](src/navigation.css) 与 [ChatPage.css](src/pages/ChatPage.css)。

| 区域 | 约定 |
| --- | --- |
| 灰白配色 | 正文背景 `#FFFFFF`，侧栏 `#F6F6F6`，分隔线 `#E5E5E5`，正文 `#202020`，次要文字 `#606060`，主按钮 `#292929`。状态用图标、文字和进度分段区分 |
| 主窗口 | 默认 1520 × 860，最小 1100 × 640。侧栏宽 248 px，可整体收起。首页输入框最宽 732 px，会话正文最宽 800 px |
| 执行详情 | 宽 376 px。工作区内容宽度小于 1064 px 时改为覆盖式面板。按 Esc 关闭后焦点回到「执行详情」 |
| 审批浮窗 | 宽 400 px，高 220–560 px。长内容在正文区域滚动，操作栏固定。Electron 使用 `showInactive` 和 `focusable: false`，保留原窗口焦点 |

## 验收记录

在 `desktop/` 目录执行 `npm test` 和 `npm run build`。构建命令包含类型检查、Vite 双入口构建和 Electron 主进程编译。

| 检查 | 本次结果 |
| --- | --- |
| 桌面端自动化 | 52 个测试文件，363 项通过。覆盖导航、首发防重、输入法组合事件、规划确认、断线重试、迟到回执、恢复、审批和核验。类型检查与构建通过 |
| 工作区布局 | 在 1520 × 860、1280 × 800、1100 × 640 及 1086 × 576 内容区检查首页、交付确认、交付成功、待核实、取消确认、恢复、上下文、用量和记忆。检查区域无横向溢出，Esc 关闭详情后焦点归位 |
| 管理页 | 12 个页面或状态在三个窗口宽度和 1、1.25 两种设备像素比下共检查 72 次。使用浏览器模拟像素比 |
| Electron | 实际启动主窗口和审批浮窗。示例审批弹出时浮窗为 400 × 308，焦点仍在主窗口。拒绝后显示「已拒绝」。长文本在 400 × 560 的浏览器浮窗中检查 |
| 交付示例 | 后端 `tests/offline/verification/test_csv_sum.py` 共 53 项通过 |

界面检查与文档截图使用合成会话和审批数据。真实模型调用、实际电脑操作和 Windows 系统缩放切换未纳入本轮测试。
