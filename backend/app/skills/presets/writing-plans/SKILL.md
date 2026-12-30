---
name: writing-plans
description: 把需求拆成实施计划，列出改动位置、依赖和验收步骤
license: MIT
metadata:
  source: https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/writing-plans/SKILL.md
  copyright: Copyright (c) 2025 Jesse Vincent
  adaptation: TaskMind 中文精简改编版
---

# 编写实施计划

用一句话描述用户完成任务后能观察到的变化。定位现有入口、相关模块、测试和仓库约定。把影响设计的未知条件列出来，先用低成本检查消除能查清的部分。

按依赖顺序拆分成可独立验证的小步骤。对每一步写明：

- 要改变的行为、对应文件和现有函数。
- 能复现缺口的例子或测试，以及期望看到的结果。
- 最小改动与必须保留的兼容行为。
- 验证命令、执行目录和判断通过的依据。

标记可并行的工作、共享文件和需要用户决定的取舍。涉及持久数据时，交代迁移和恢复办法。最后用一个贯穿各层的真实用例检查计划是否覆盖目标。用户只要求计划时，交付计划并保留工作区现状。
