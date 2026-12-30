"""手动会话的显式能力选择。只解析新输入开头连续的 /skill 与 /mcp。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable

from app.mcp import MCPConfigurationError, MCPToolAdapter
from app.models.types import AgentMode, Message, MessageRole, ToolPermission
from app.skills import SKILL_READ_TOOL_NAME, SkillReadTool, valid_skill_name
from app.tools.catalog import TOOL_SEARCH_NAME
from app.tools.registry import ToolRegistry

from .context_session import RuntimeContextSession
from .errors import AgentRuntimeError
from .event_stream import EventEmitter

_PREFIX = re.compile(r"/(skill|mcp)(?=\s|\Z)[ \t]*(\S*)\s*")
MANUAL_SELECTION = "taskmind_manual_selection"
MCPToolLookup = Callable[[], Awaitable[dict[str, MCPToolAdapter]]]


class SlashCommandError(AgentRuntimeError):
    """显式指定的能力不可用时，停止本轮并向用户说明原因。"""


def selections(messages: Iterable[Message]) -> list[tuple[str, str]]:
    commands = []
    for message in messages:
        if message.role is not MessageRole.USER:
            continue
        text = (message.content or "").lstrip()
        start = 0
        while match := _PREFIX.match(text, start):
            commands.append((match[1], match[2]))
            start = match.end()
    return commands


async def activate_selections(
    commands: list[tuple[str, str]],
    *,
    mode: AgentMode,
    closing: bool,
    scope: frozenset[str] | None,
    registry: ToolRegistry,
    session: RuntimeContextSession,
    activated_tools: set[str],
    mcp_lookup: MCPToolLookup | None,
    emitter: EventEmitter,
    step: int,
) -> frozenset[str] | None:
    """按本步权限激活，返回叠加所有新技能限制后的执行范围。"""
    if mode is not AgentMode.NORMAL:
        raise SlashCommandError("规划模式无法使用技能或 MCP，请切换到普通模式。")
    if closing:
        raise SlashCommandError("本轮正在收尾，请在下一轮使用技能或 MCP。")

    # 和同批 skill_read 一样，使用批次开始前的发现权限。选中的 MCP
    # 必须同时满足所有新技能的 allowed-tools，实际调用仍走正常审批。
    visible = {
        tool.name
        for tool in registry.model_definitions_for_mode(
            mode, activated_names=activated_tools, allowed_tools=scope
        )
        if tool.permission is ToolPermission.ALLOWED
    }
    requested = set()
    for kind, name in dict.fromkeys(commands):
        if kind == "skill":
            if not valid_skill_name(name):
                raise SlashCommandError("请在 /skill 后填写有效的技能名。")
            if name in session.active_skill_names:
                continue
            if SKILL_READ_TOOL_NAME not in visible or not isinstance(
                registry.get(SKILL_READ_TOOL_NAME), SkillReadTool
            ):
                raise SlashCommandError("当前任务的工具权限不允许加载技能。")
            error = await session.activate_named_skill(name, emitter=emitter, step=step)
            if error:
                raise SlashCommandError(error)
        else:
            if not name.startswith("mcp__") or not registry.is_deferred(name):
                raise SlashCommandError(
                    "未找到指定的 MCP 工具，请从 / 菜单选择已连接的工具。"
                )
            if TOOL_SEARCH_NAME not in visible and name not in activated_tools:
                raise SlashCommandError("当前任务的工具权限不允许加载 MCP。")
            requested.add(name)

    narrowed = session.active_skill_tool_scope
    if narrowed is not None:
        scope = narrowed if scope is None else scope & narrowed
    if scope is not None and not requested.issubset(scope):
        raise SlashCommandError("所选 MCP 工具超出了本轮任务或技能允许的范围。")
    if requested:
        # 列表打开后可能已更改配置。每批只复核一次，禁止回退到旧连接。
        try:
            available = await mcp_lookup() if mcp_lookup else {}
        except (MCPConfigurationError, OSError, UnicodeError):
            raise SlashCommandError("无法读取 MCP 配置，请检查扩展设置。") from None
        for name in sorted(requested):
            if name not in available or available[name] is not registry.get(name):
                raise SlashCommandError(
                    f"MCP 工具 {name} 已不可用，请检查扩展权限和连接，"
                    "修改配置后请重启。"
                )
        activated_tools.update(requested)
    return scope
