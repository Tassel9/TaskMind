---
name: skill-creator
description: 创建或改进技能，把反复使用的流程写成可验证的 SKILL.md
license: Apache-2.0
metadata:
  source: https://github.com/anthropics/skills/blob/719bc4d770751e89b8937629f83a2f87bcdef070/skills/skill-creator/SKILL.md
  copyright: Copyright 2026 Anthropic, PBC.
  adaptation: TaskMind 中文精简改编版
---

# 创建技能

1. 从用户提供的真实任务提炼输入、输出、成功条件和容易出错的判断。优先复用已有例子，缺少关键条件时再追问。更新技能前先读取旧版，保留仍有效的约束。
2. 交付一个能直接使用的 SKILL.md。目录名和 name 相同，最长 64 字符，用小写字母或数字，词间用单连字符。description 写清触发场景和产物。正文写具体步骤、异常处理和验收方法，移除密钥、个人路径和一次性数据。
3. 用一个典型请求和一个边界请求检查输出，再给一个相似但不应触发的例子。可以运行时，对同一输入比较使用前后的结果，修正失败处。分清实测结果和待测用例。

最小示例

```markdown
---
name: invoice-check
description: 核对发票明细与汇总金额，列出差额
---

按币种汇总含税金额。发票号重复时单列并暂停计入。逐组计算明细合计减申报金额，列明差额和涉及的行号。
```

用户明确要求保存已验证的方法且可用 skill_propose 时，提交待审核候选并说明状态。其他情况交付完整文本，可在「扩展能力 → 手动添加技能」填写名称、描述和正文。
