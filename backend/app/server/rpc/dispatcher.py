"""RPC method 注册表与派发。

所有 RPC method 必须显式 ``register``，禁止 ``getattr(application, method)`` /
``eval`` / 任意字符串调用 Python 对象。handler 接收 ``(params, ctx)``：
- ``params``：请求参数 dict；
- ``ctx``：``RpcContext``，至少持有 Application 与当前 RpcConnection。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .protocol import INVALID_STATE, JsonRpcError, RpcErrorCode

if TYPE_CHECKING:
    from app.application import Application
    from app.server.governed.workspace import GovernedWorkspace
    from app.server.workspace_host import WorkspaceHost
    from app.server.workspaces import WorkspaceCatalog

    from .connection import RpcConnection

logger = logging.getLogger("taskmind.server.rpc.dispatcher")

Handler = Callable[[dict[str, Any], "RpcContext"], Awaitable[Any]]


class RpcContext:
    """一次 RPC 调用的上下文。"""

    def __init__(
        self,
        application: Application | GovernedWorkspace,
        connection: RpcConnection,
        *,
        request_id: str | int | None = None,
    ) -> None:
        self.application = application
        self.connection = connection
        self.request_id = request_id
        session = getattr(connection, "session", None)
        self.principal = session.principal if session else None
        self.workspace_host: WorkspaceHost | None = None
        self.hub = getattr(connection, "hub", None)


class RpcDispatcher:
    """显式 method 注册表。"""

    def __init__(self, catalog: WorkspaceCatalog | None = None) -> None:
        self._catalog = catalog
        self.in_flight = 0
        self._methods: dict[str, Handler] = {}
        self.authorize: Callable[[Any, str], None] | None = None

    def register(self, method: str, handler: Handler) -> None:
        if not method or not method.strip():
            raise ValueError("rpc method name cannot be empty")
        if method in self._methods:
            raise ValueError(f"duplicate rpc method: {method}")
        self._methods[method] = handler

    def register_many(self, handlers: dict[str, Handler]) -> None:
        for name, handler in handlers.items():
            self.register(name, handler)

    def has_method(self, method: str) -> bool:
        return method in self._methods

    async def dispatch(
        self,
        method: str,
        params: dict[str, Any],
        ctx: RpcContext,
    ) -> Any:
        """派发一个 method；未注册 → Method not found；异常 → Internal error。"""

        if self.authorize:
            self.authorize(ctx.principal, method)
        handler = self._methods.get(method)
        if handler is None:
            raise JsonRpcError(
                RpcErrorCode.METHOD_NOT_FOUND,
                f"Method not found: {method}",
            )
        if self._catalog and self._catalog.pending:
            if self._catalog.host:
                raise JsonRpcError(INVALID_STATE, "正在切换工作区，请稍后再试。")
            raise JsonRpcError(INVALID_STATE, "正在切换工作区，请等待重连。")
        if self._catalog and self._catalog.host:
            if ctx.application is not self._catalog.host.current:
                raise JsonRpcError(INVALID_STATE, "工作区已变更，请重新连接。")
            if (
                method in {"system.restart", "workspace.switch"}
                and self._catalog.host.basalt_switching
            ):
                raise JsonRpcError(INVALID_STATE, "正在切换本机模型，请稍候。")
            if method == "system.restart" and self._catalog.host.background():
                raise JsonRpcError(
                    INVALID_STATE, "其他工作区有任务进行中，请稍后重启。"
                )
        host = self._catalog.host if self._catalog else None
        ctx.workspace_host = host
        if host and method != "workspace.switch":
            host.requests[ctx.application] += 1
        self.in_flight += 1
        try:
            return await handler(params, ctx)
        except JsonRpcError:
            raise
        except Exception as exc:  # noqa: BLE001 - 不向客户端泄漏 traceback
            logger.exception("rpc method %r failed", method)
            raise JsonRpcError(
                RpcErrorCode.INTERNAL_ERROR,
                "Internal error",
            ) from exc
        finally:
            self.in_flight -= 1
            if host and method != "workspace.switch":
                host.requests[ctx.application] -= 1
                if not host.requests[ctx.application]:
                    del host.requests[ctx.application]


def rpc_method(name: str) -> Callable[[Handler], Handler]:
    """装饰器式注册标记：配合 ``register_all_decorated`` 使用。"""

    def decorate(fn: Handler) -> Handler:
        fn._rpc_name = name  # type: ignore[attr-defined]
        return fn

    return decorate


__all__ = ["Handler", "RpcContext", "RpcDispatcher", "rpc_method"]
