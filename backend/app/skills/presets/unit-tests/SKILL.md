---
name: unit-tests
description: 编写单元测试和回归用例，稳定异步、时间与跨平台测试
license: MIT
metadata:
  source: https://github.com/anomalyco/opencode/blob/489521eda982a469b77cc1eeb6a9c9819f196d44/.opencode/skills/unit-tests/SKILL.md
  copyright: Copyright (c) 2025 opencode
  adaptation: TaskMind 中文精简改编版
---

# 编写稳定的单元测试

读相邻测试，沿用仓库的框架和夹具。从调用方可观察的结果定义断言。选一个正常输入、一个边界或错误输入，修复缺陷时先让回归用例在原实现上失败。

- 每个用例创建自己的临时目录和状态，结束时释放连接、定时器与补丁。用路径库拼接路径，分别考虑 Windows 和 POSIX 的分隔符及权限。
- 异步测试用事件、可控的时钟或完成信号推动执行。超时只作等待上限。测试取消时，先确认操作已经进入目标阶段。
- 优先走真实业务逻辑，在外部网络、系统时间等边界替换依赖。检查可见结果和副作用，包括失败时是否留下部分写入。

先单独跑新用例，再跑相关套件。偶发问题要重复运行并记录失败次数、命令和未覆盖平台。
