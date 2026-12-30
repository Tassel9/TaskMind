"""MCP Server 生命周期、工具发现与注册管理。"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Sequence
from typing import Any

from app.run_scope import ensure_active
from app.sandbox import SandboxFilesystemMode, SandboxSupervisor
from app.sandbox.authorization import ExecutionInfo
from app.sandbox.preflight import preflight_mcp
from app.sandbox.windows import BACKEND
from app.tools.registry import ToolRegistry

from .client import MCPClientProtocol, MCPToolConnection, StdioMCPClient
from .errors import MCPConfigurationError, MCPConnectionError
from .models import (
    MCPServerConfig,
    MCPServerState,
    MCPServerStatus,
)
from .tool import MCPToolAdapter
from .trust import execution_for

MCPClientFactory = Callable[[MCPServerConfig], MCPClientProtocol]
_INVALID_TOOL_NAME = re.compile(r"[^a-zA-Z0-9_]+")


class _IsolatedCalls:
    """One private process and input snapshot per authorized dispatch."""

    def __init__(
        self,
        config: MCPServerConfig,
        factory: MCPClientFactory,
        supervisor: SandboxSupervisor | None,
    ) -> None:
        self._config = config.model_copy(deep=True)
        self._factory = factory
        self._supervisor = supervisor
        self._active: set[asyncio.Task[str]] = set()
        self._closing: set[asyncio.Task[str]] = set()
        self._closed = False

    def execution_info(
        self, name: str, arguments: dict[str, Any]
    ) -> ExecutionInfo | None:
        if self._supervisor is None:  # In-memory test transport
            return None
        return execution_for(self._config, self._supervisor, arguments, tool=name)

    async def _invoke(
        self, name: str, arguments: dict[str, Any], check_active: Callable[[], None]
    ) -> str:
        # The SDK's AnyIO contexts must enter and exit in the same task.
        check_active()
        client = self._factory(self._config)
        try:
            await client.start()
            check_active()
            launch = getattr(client, "launch_spec", None)
            if not launch or launch.backend != BACKEND or not launch.sandboxed:
                raise MCPConnectionError("isolated MCP session unavailable")
            return await client.call_tool(name, arguments)
        finally:
            owner = asyncio.current_task()
            assert owner is not None
            self._closing.add(owner)
            await client.close()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        # Deliver any pending cancellation before taking the baseline. A caller
        # may have handled an earlier cancellation without calling uncancel().
        await asyncio.sleep(0)
        if self._closed:
            raise MCPConnectionError("MCP manager closed")
        caller = asyncio.current_task()
        assert caller is not None
        prior_cancellations = caller.cancelling()

        def check_active() -> None:
            # The shielded SDK task can resume before its caller reaches _stop.
            ensure_active()
            if self._closed or caller.cancelling() > prior_cancellations:
                raise asyncio.CancelledError

        call = asyncio.create_task(self._invoke(name, arguments, check_active))
        self._active.add(call)
        try:
            return await asyncio.shield(call)
        except asyncio.CancelledError:
            await self._stop((call,))
            raise
        finally:
            self._active.discard(call)
            self._closing.discard(call)

    async def _stop(self, calls: tuple[asyncio.Task[str], ...]) -> None:
        for call in calls:
            if call not in self._closing and not call.cancelling():
                call.cancel()
        # A second cancellation (e.g. shutdown racing a timeout) must not
        # interrupt SDK cleanup or release the caller before cleanup completes.
        stopped = asyncio.gather(*calls, return_exceptions=True)
        cancelled = False
        while not stopped.done():
            try:
                await asyncio.shield(stopped)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def close(self) -> None:
        self._closed = True
        await self._stop(tuple(self._active))


class MCPClientManager:
    """隔离管理多个 MCP Server；单个失败不影响其他服务器。"""

    def __init__(
        self,
        configs: Sequence[MCPServerConfig],
        *,
        client_factory: MCPClientFactory | None = None,
        sandbox_supervisor: SandboxSupervisor | None = None,
        host_confirmed: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._configs = {config.name: config for config in configs}
        if len(self._configs) != len(configs):
            raise MCPConfigurationError("MCP Server 名称不能重复")
        self._supervisor = sandbox_supervisor
        self._client_factory = client_factory or (
            lambda config: StdioMCPClient(
                config,
                sandbox_supervisor=sandbox_supervisor,
                host_confirmed=host_confirmed,
            )
        )
        self._clients: dict[str, MCPToolConnection] = {}
        self._registered_names: dict[str, tuple[str, ...]] = {}
        self._states = {
            config.name: MCPServerStatus(
                name=config.name,
                state=MCPServerState.STOPPED,
            )
            for config in self._configs.values()
        }

    async def start(self, registry: ToolRegistry) -> tuple[MCPServerStatus, ...]:
        """启动全部启用服务器并将发现的工具注册到现有 Registry。"""

        for config in self._configs.values():
            if not config.enabled:
                continue
            await self._start_server(config, registry)
        return self.statuses()

    async def _start_server(
        self,
        config: MCPServerConfig,
        registry: ToolRegistry,
    ) -> None:
        if config.name in self._clients:
            return
        self._set_status(config.name, MCPServerState.STARTING)
        if self._supervisor is not None:
            # Validate the complete policy, then drop the private inputs for discovery.
            report = await asyncio.to_thread(preflight_mcp, config, self._supervisor)
            if not report.supported:
                self._set_status(
                    config.name,
                    MCPServerState.FAILED,
                    error="。".join((*report.reasons, *report.suggestions)),
                )
                return
        # Discovery runs before tool authorization. Do not transfer private
        # inputs until the executor dispatches a specific approved call.
        discovery = config
        if (
            config.sandbox.filesystem is SandboxFilesystemMode.NONE
            and config.sandbox.input_files
        ):
            self._set_status(
                config.name,
                MCPServerState.FAILED,
                error="filesystem=none does not allow input_files",
            )
            return
        if config.sandbox.filesystem is not SandboxFilesystemMode.HOST:
            discovery = config.model_copy(
                update={
                    "sandbox": config.sandbox.model_copy(update={"input_files": ()})
                }
            )
        client = self._client_factory(discovery)
        connection: MCPToolConnection = client
        registered: list[str] = []
        try:
            await client.start()
            remote_tools = await client.list_tools()
            launch = getattr(client, "launch_spec", None)
            if launch and launch.backend == BACKEND:
                connection = _IsolatedCalls(
                    config,
                    self._client_factory,
                    getattr(client, "sandbox_supervisor", None),
                )
                await client.close()
            adapters = _build_adapters(
                config,
                connection,
                remote_tools,
                on_result=lambda success: self._record_call(config.name, success),
            )
            for adapter in adapters:
                # MCP 工具默认延迟暴露，避免每一步都发送全部远端 Schema。
                registry.register(adapter, deferred=True)
                registered.append(adapter.definition.name)
        except (Exception, asyncio.CancelledError) as exc:
            for name in reversed(registered):
                registry.unregister(name)
            try:
                await connection.close()
            except Exception:
                pass
            if isinstance(exc, asyncio.CancelledError):
                self._set_status(config.name, MCPServerState.STOPPED)
                raise
            self._set_status(
                config.name,
                MCPServerState.FAILED,
                error=f"{type(exc).__name__}: {exc}",
                handshake_ok=getattr(client, "handshake_ok", None),
            )
            return
        self._clients[config.name] = connection
        self._registered_names[config.name] = tuple(registered)
        self._set_status(
            config.name,
            MCPServerState.RUNNING,
            tool_names=tuple(registered),
            sandboxed=getattr(launch, "sandboxed", None),
            sandbox_backend=getattr(launch, "backend", None),
        )

    async def close(self, registry: ToolRegistry | None = None) -> None:
        """关闭全部连接；传入 Registry 时同时注销 MCP 工具。"""

        for server_name, client in reversed(tuple(self._clients.items())):
            if registry is not None:
                for name in self._registered_names.get(server_name, ()):
                    try:
                        registry.unregister(name)
                    except KeyError:
                        pass
            try:
                await client.close()
            except Exception as exc:
                self._set_status(
                    server_name,
                    MCPServerState.FAILED,
                    error=f"关闭失败: {type(exc).__name__}: {exc}",
                )
                continue
            self._set_status(server_name, MCPServerState.STOPPED)
        self._clients.clear()
        self._registered_names.clear()

    def statuses(self) -> tuple[MCPServerStatus, ...]:
        """按配置顺序返回不可变状态快照。"""

        return tuple(self._states[name] for name in self._configs)

    def current_tool_names(self, server: MCPServerConfig) -> tuple[str, ...]:
        """仅在连接运行中且磁盘配置仍与启动配置一致时返回工具名。"""

        if self._configs.get(server.name) != server:
            return ()
        status = self._states[server.name]
        return status.tool_names if status.state is MCPServerState.RUNNING else ()

    def _record_call(self, name: str, success: bool) -> None:
        current = self._states[name]
        if current.state is MCPServerState.RUNNING:
            self._states[name] = current.model_copy(update={"last_call_ok": success})

    def _set_status(
        self,
        name: str,
        state: MCPServerState,
        *,
        tool_names: tuple[str, ...] = (),
        error: str | None = None,
        sandboxed: bool | None = None,
        sandbox_backend: str | None = None,
        handshake_ok: bool | None = None,
    ) -> None:
        self._states[name] = MCPServerStatus(
            name=name,
            state=state,
            tool_names=tool_names,
            error=error,
            sandboxed=sandboxed,
            sandbox_backend=sandbox_backend,
            handshake_ok=True if state is MCPServerState.RUNNING else handshake_ok,
        )


def mcp_tool_name(server_name: str, remote_name: str) -> str:
    """生成模型可见的稳定命名空间，兼容工具名字符约束。"""

    normalized = _INVALID_TOOL_NAME.sub("_", remote_name).strip("_")
    if not normalized:
        raise MCPConfigurationError(
            f"MCP Server '{server_name}' 返回了无法注册的工具名 {remote_name!r}"
        )
    return f"mcp__{server_name}__{normalized}"


def _build_adapters(
    config: MCPServerConfig,
    client: MCPToolConnection,
    remote_tools: Sequence,
    *,
    on_result: Callable[[bool], None],
) -> tuple[MCPToolAdapter, ...]:
    adapters: list[MCPToolAdapter] = []
    seen: set[str] = set()
    for remote_tool in remote_tools:
        registered_name = mcp_tool_name(config.name, remote_tool.name)
        if registered_name in seen:
            raise MCPConfigurationError(
                f"MCP Server '{config.name}' 的工具名规范化后发生冲突: "
                f"{registered_name}"
            )
        seen.add(registered_name)
        adapters.append(
            MCPToolAdapter(
                server_name=config.name,
                registered_name=registered_name,
                remote_tool=remote_tool,
                client=client,
                permission=config.permission,
                on_result=on_result,
            )
        )
    return tuple(adapters)


__all__ = ["MCPClientFactory", "MCPClientManager", "mcp_tool_name"]
