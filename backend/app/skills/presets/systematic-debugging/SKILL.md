---
name: systematic-debugging
description: 排查报错、运行异常或偶发故障，复现根因并验证修复
license: MIT
metadata:
  source: https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/systematic-debugging/SKILL.md
  copyright: Copyright (c) 2025 Jesse Vincent
  adaptation: TaskMind 中文精简改编版
---

# 系统排错

1. 记录触发命令、版本、最小输入、预期和实际结果。读完第一处异常及其调用链，检查最近的改动。偶发问题先记录复现频率和环境差异。
2. 找一个正常样本对照。沿数据经过的边界追踪输入和输出，在首次偏离预期的位置收集证据。日志要避开凭据和个人信息。
3. 写出能被推翻的根因假设，说明若假设成立应看到什么。每次只改变一个条件。结果不符就更新假设，保留有区分力的证据。
4. 用最小失败用例锁定问题，再修改根因。重复原始操作，运行邻近回归并覆盖正常路径。偶发问题使用相同轮数复测。

交付触发条件、根因证据、修复内容和实测结果。无法复现时说明已排除的条件和下一项最有用的观测。
