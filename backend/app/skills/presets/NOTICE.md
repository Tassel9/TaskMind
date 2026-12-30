# TaskMind 预置技能来源

本目录随 TaskMind 发布。以下中文改编版重新编写了流程和例子，精简了原文，并移除了原项目特有的命令、脚本和运行环境依赖。各技能的 `metadata.source` 指向改编时使用的固定版本。

| TaskMind 技能 | 上游与原技能 | 版权与许可 |
| --- | --- | --- |
| skill-creator、mcp-builder、frontend-design、weekly-report | [anthropics/skills](https://github.com/anthropics/skills/tree/719bc4d770751e89b8937629f83a2f87bcdef070/skills) 同名技能，weekly-report 取材于 internal-comms 的 3P updates | Copyright 2026 Anthropic, PBC. · [Apache-2.0](LICENSE-anthropic.txt) |
| systematic-debugging、writing-plans | [obra/superpowers](https://github.com/obra/superpowers/tree/522986dabe61efd8bee711a6ffe30df679cf6195/skills) 同名技能 | Copyright (c) 2025 Jesse Vincent · [MIT](LICENSE-superpowers.txt) |
| unit-tests | [anomalyco/opencode](https://github.com/anomalyco/opencode/tree/489521eda982a469b77cc1eeb6a9c9819f196d44/.opencode/skills) 的 unit-tests | Copyright (c) 2025 opencode · [MIT](LICENSE-opencode.txt) |

meeting-notes 和 data-analysis 为 TaskMind 编写。安装预置技能时只读取各自的 `SKILL.md`，不下载或执行第三方代码。
