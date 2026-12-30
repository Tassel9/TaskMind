"""斜杠菜单和发送时共享的 MCP 工具查询。"""

from __future__ import annotations

from app.tools.registry import ToolRegistry

from .config import MCPConfigurationStore
from .manager import MCPClientManager
from .tool import MCPToolAdapter


async def available_mcp_tools(
    store: MCPConfigurationStore,
    manager: MCPClientManager | None,
    registry: ToolRegistry | None,
) -> dict[str, MCPToolAdapter]:
    """一次读取当前配置，核对连接与注册表，不启动或调用远端工具。"""

    if manager is None or registry is None:
        return {}
    tools: dict[str, MCPToolAdapter] = {}
    for server in (await store.load()).servers:
        if (
            not server.enabled
            or not server.permission.model_visible()
            or store.restart_required(server.name)
        ):
            continue
        for name in manager.current_tool_names(server):
            if not registry.is_deferred(name):
                continue
            tool = registry.get(name)
            if (
                isinstance(tool, MCPToolAdapter)
                and tool.server_name == server.name
                and tool.definition.permission == server.permission
            ):
                tools[name] = tool
    return tools
