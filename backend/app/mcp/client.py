"""基于官方 SDK 的 stdio MCP 客户端。"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import Any, Protocol

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult

from app.sandbox import SandboxLaunchSpec, SandboxSupervisor, SandboxUnavailableError
from app.sandbox.authorization import ExecutionInfo, digest, verify_launch
from app.sandbox.capacity import capacity
from app.sandbox.preflight import prepare_mcp_launch
from app.sandbox.windows import activate

from .errors import MCPConnectionError, MCPToolCallError, MCPToolDiscoveryError
from .models import MCPRemoteTool, MCPServerConfig
from .trust import execution_for, host_execution

_ENV_REFERENCE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_SAFE_INHERITED_ENVIRONMENT = (
    "HOME",
    "LANG",
    "LC_ALL",
    "PATH",
    "SSL_CERT_DIR",
    "SSL_CERT_FILE",
    "TMPDIR",
)


class MCPToolConnection(Protocol):
    """A persistent host session or a factory for isolated calls."""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str: ...

    async def close(self) -> None: ...


class MCPClientProtocol(MCPToolConnection, Protocol):
    """管理器依赖的最小客户端接口，便于离线替换。"""

    async def start(self) -> None: ...

    async def list_tools(self) -> tuple[MCPRemoteTool, ...]: ...


class StdioMCPClient:
    """维护一个 MCP stdio 子进程及其 ClientSession。"""

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        sandbox_supervisor: SandboxSupervisor | None = None,
        host_confirmed: Callable[[str, str], bool] | None = None,
    ) -> None:
        self.config = config
        self.sandbox_supervisor = sandbox_supervisor
        self._host_confirmed = host_confirmed
        self._started_host_signature: str | None = None
        self.handshake_ok: bool | None = None
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self.launch_spec: SandboxLaunchSpec | None = None

    def _check_host(self, spec: SandboxLaunchSpec) -> str | None:
        if spec.backend != "host":
            return None
        assert self.sandbox_supervisor is not None
        identity = host_execution(self.config, self.sandbox_supervisor)
        signature = identity.signature
        if self._started_host_signature and signature != self._started_host_signature:
            raise SandboxUnavailableError("宿主启动身份已变化，请重新确认并重启服务")
        if (
            identity.launch_sha256 != digest(spec.model_dump(mode="json"))
            or self._host_confirmed is None
            or not self._host_confirmed(self.config.name, signature)
        ):
            raise SandboxUnavailableError("请先在扩展设置中确认该程序的宿主启动权限")
        return signature

    def execution_info(self, name: str, arguments: dict[str, Any]) -> ExecutionInfo:
        if not self.sandbox_supervisor or not self.launch_spec:
            raise MCPConnectionError("MCP 服务尚未启动")
        self._check_host(self.launch_spec)
        return execution_for(self.config, self.sandbox_supervisor, arguments, tool=name)

    async def start(self) -> None:
        """启动子进程并完成 MCP initialize 握手。"""

        if self._session is not None:
            return
        stack = AsyncExitStack()
        self.handshake_ok = None
        try:
            spec = self._prepare_launch()
            assert self.sandbox_supervisor is not None
            host_signature = self._check_host(spec)
            verify_launch(spec)
            async with asyncio.timeout(self.config.startup_timeout_seconds):
                await stack.enter_async_context(capacity.slot(spec.backend))
            launch = stack.enter_context(
                activate(
                    spec,
                    self.sandbox_supervisor.workspace_root,
                    self.config.sandbox.input_files,
                )
            )
            async with asyncio.timeout(self.config.startup_timeout_seconds):
                streams = await stack.enter_async_context(
                    stdio_client(
                        StdioServerParameters(
                            command=launch.command,
                            args=list(launch.args),
                            env=launch.env,
                            cwd=launch.cwd,
                        )
                    )
                )
                session = await stack.enter_async_context(ClientSession(*streams))
                self.handshake_ok = False
                await session.initialize()
                self.handshake_ok = True
        except asyncio.CancelledError:
            await _close_quietly(stack)
            raise
        except Exception as exc:
            await _close_quietly(stack)
            raise MCPConnectionError(
                f"MCP Server '{self.config.name}' 启动失败: {type(exc).__name__}: {exc}"
            ) from exc
        self._stack = stack
        self._session = session
        self.launch_spec = launch
        self._started_host_signature = host_signature

    async def list_tools(self) -> tuple[MCPRemoteTool, ...]:
        """发现服务器暴露的全部工具。"""

        session = self._require_session()
        try:
            async with asyncio.timeout(self.config.call_timeout_seconds):
                result = await session.list_tools()
        except Exception as exc:
            raise MCPToolDiscoveryError(
                f"MCP Server '{self.config.name}' 工具发现失败: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        return tuple(
            MCPRemoteTool(
                name=tool.name,
                description=tool.description or "",
                input_schema=tool.inputSchema,
            )
            for tool in result.tools
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """调用远端工具并把 MCP 内容转换为文本。"""

        session = self._require_session()
        if self.launch_spec and self.launch_spec.backend == "host":
            self._check_host(self.launch_spec)
            verify_launch(self.launch_spec)
        try:
            async with asyncio.timeout(self.config.call_timeout_seconds):
                result = await session.call_tool(name, arguments)
        except Exception as exc:
            raise MCPToolCallError(
                f"MCP 工具 '{self.config.name}/{name}' 调用失败: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        output = serialize_mcp_result(result)
        if result.isError:
            raise MCPToolCallError(
                f"MCP 工具 '{self.config.name}/{name}' 返回错误: {output}"
            )
        return output

    async def close(self) -> None:
        """关闭会话与 stdio 子进程；可重复调用。"""

        stack = self._stack
        self._stack = None
        self._session = None
        self._started_host_signature = None
        if stack is not None:
            await stack.aclose()

    def _prepare_launch(self) -> SandboxLaunchSpec:
        if self.sandbox_supervisor is None:
            _resolve_environment(self.config)
            raise SandboxUnavailableError("MCP requires a sandbox supervisor")
        return prepare_mcp_launch(self.config, self.sandbox_supervisor)

    def _require_session(self) -> ClientSession:
        if self._session is None:
            raise MCPConnectionError(f"MCP Server '{self.config.name}' 尚未连接")
        return self._session


def serialize_mcp_result(result: CallToolResult) -> str:
    """保留 MCP 多段内容与 structuredContent，不丢失非文本结果。"""

    if len(result.content) == 1 and result.content[0].type == "text":
        text = result.content[0].text
        if result.structuredContent is None:
            return text
    payload: dict[str, Any] = {
        "content": [
            item.model_dump(mode="json", by_alias=True, exclude_none=True)
            for item in result.content
        ]
    }
    if result.structuredContent is not None:
        payload["structured_content"] = result.structuredContent
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


async def _close_quietly(stack: AsyncExitStack) -> None:
    try:
        await stack.aclose()
    except BaseException:
        pass


def _resolve_environment(config: MCPServerConfig) -> dict[str, str]:
    """从白名单环境开始解析引用，不再继承 Host 的全部密钥。"""

    resolved = {
        key: os.environ[key]
        for key in _SAFE_INHERITED_ENVIRONMENT
        if os.environ.get(key)
    }
    for key, value in config.env.items():
        match = _ENV_REFERENCE.fullmatch(value)
        if match is None:
            resolved[key] = value
            continue
        variable = match.group(1)
        if variable not in os.environ:
            raise MCPConnectionError(
                f"MCP Server '{config.name}' 缺少环境变量 {variable}"
            )
        resolved[key] = os.environ[variable]
    return resolved


__all__ = ["MCPClientProtocol", "StdioMCPClient", "serialize_mcp_result"]
