"""把远端 MCP 工具适配成 TaskMind BaseTool。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.models.types import ToolDefinition, ToolPermission
from app.sandbox.authorization import ExecutionInfo
from app.tools.base import BaseTool

from .client import MCPToolConnection
from .models import MCPRemoteTool


class MCPToolAdapter(BaseTool):
    """让 MCP 工具复用现有权限、Hook、超时和日志执行链。"""

    def __init__(
        self,
        *,
        server_name: str,
        registered_name: str,
        remote_tool: MCPRemoteTool,
        client: MCPToolConnection,
        permission: ToolPermission,
        on_result: Callable[[bool], None] | None = None,
    ) -> None:
        self.server_name = server_name
        self.remote_name = remote_tool.name
        self._client = client
        self._on_result = on_result
        self._definition = ToolDefinition(
            name=registered_name,
            description=(
                f"[MCP: {server_name}] {remote_tool.description}"
                if remote_tool.description
                else f"由 MCP Server '{server_name}' 提供的工具"
            ),
            parameters=remote_tool.input_schema,
            permission=permission,
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def execution_info(self, arguments: dict[str, Any]) -> ExecutionInfo | None:
        describe = getattr(self._client, "execution_info", None)
        return describe(self.remote_name, arguments) if describe else None

    async def execute(self, arguments: dict[str, Any]) -> str:
        success = False
        try:
            result = await self._client.call_tool(self.remote_name, arguments)
            success = True
            return result
        finally:
            if self._on_result:
                self._on_result(success)


__all__ = ["MCPToolAdapter"]
