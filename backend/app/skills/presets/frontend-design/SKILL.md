---
name: frontend-design
description: 设计或实现网页、桌面界面和组件，检查布局与交互
license: Apache-2.0
metadata:
  source: https://github.com/anthropics/skills/blob/719bc4d770751e89b8937629f83a2f87bcdef070/skills/frontend-design/SKILL.md
  copyright: Copyright 2026 Anthropic, PBC.
  adaptation: TaskMind 中文精简改编版
---

# 前端设计与实现

先走一遍用户的关键操作。查看现有页面、主题变量、组件库和参考图，确认主要动作及不同屏宽下最重要的信息。沿用产品已有的字体、色彩和间距规则。

1. 先确定内容层级、阅读顺序和主操作位置，再选择能强化用途的视觉细节。用真实长度的数据检查排版。对齐同类控件，突出当前选择，避免用重复卡片分割连续内容。
2. 在项目现有技术栈中实现可用界面，连接真实数据与事件。覆盖加载、无数据、错误、禁用和恢复路径。保留键盘导航、可见焦点、可访问名称和减少动态效果的偏好。
3. 用窄屏、常用桌面宽度和超长内容逐项检查溢出、遮挡与滚动。走通关键操作并截图检查层级和对比度。交付改动、验证结果及未覆盖的状态。
