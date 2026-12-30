---
name: mcp-builder
description: 开发或接入 MCP 服务，设计工具参数并验证本地调用
license: Apache-2.0
metadata:
  source: https://github.com/anthropics/skills/blob/719bc4d770751e89b8937629f83a2f87bcdef070/skills/mcp-builder/SKILL.md
  copyright: Copyright 2026 Anthropic, PBC.
  adaptation: TaskMind 中文精简改编版
---

# 开发 MCP 工具

1. 选一个用户真正要完成的操作，核对目标 API、鉴权方式、SDK 版本和现有项目语言。写下成功输入、返回示例和失败情形。
2. 先做一个最小可运行工具。用动词和对象命名，描述适用范围，为必填项、类型、枚举和分页上限提供清晰约束。错误应指明用户能修正的参数，输出只保留本次需要的字段。
3. 区分查询和写操作，按最小权限申请凭据，通过环境变量引用。使用本地 stdio 时，标准输出留给协议，日志发到标准错误。按目标客户端实际支持的字段写启动配置。
4. 在隔离环境通过客户端完成初始化、列举工具和一次只读调用，另测非法参数和服务不可用。修改外部数据前核实授权。

交付源文件、启动命令、占位配置和实测结果。接入 TaskMind 时，在「扩展能力 → MCP」添加服务并核对启动权限，重启本地服务后用 /mcp 验证工具是否出现。
