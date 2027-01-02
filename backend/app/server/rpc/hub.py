"""RpcHub：维护所有已连接的 RpcConnection，并向它们广播 JSON-RPC notification。

链路保持：

    AgentRuntime → AgentEvent
        ↓ CompositeEventHandler
    SQLiteTraceEventHandler（持久化）
    + RpcBroadcastEventHandler → RpcHub → 各 WebSocket 客户端

Automation 与 manual dispatch 都经过 ConversationService 的 shared_event_handler，
因此走同一条广播链。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.agent.events import AgentEvent, AgentEventHandler, AgentEventType

from .connection import RpcConnection
from .protocol import COMPACT_OMIT

logger = logging.getLogger("taskmind.server.rpc.hub")


class RpcHub:
    """进程内维护已连接的 RPC 连接并广播 notification。"""

    def __init__(self) -> None:
        self._connections: set[RpcConnection] = set()
        self._lock = asyncio.Lock()

    async def register(self, connection: RpcConnection) -> None:
        async with self._lock:
            self._connections.add(connection)
        logger.debug("rpc connection registered (%d)", len(self._connections))

    async def unregister(self, connection: RpcConnection) -> None:
        async with self._lock:
            self._connections.discard(connection)
        logger.debug("rpc connection unregistered (%d)", len(self._connections))

    async def retire(self, main: RpcConnection) -> None:
        """Approval windows reconnect to the new hub with their own credentials."""
        async with self._lock:
            peers = self._connections.difference({main})
            self._connections.clear()
        await asyncio.gather(
            *(peer.reconnect() for peer in peers), return_exceptions=True
        )

    async def broadcast(self, method: str, params: Any) -> None:
        """向所有已连接客户端广播一条 notification（单个失败不影响其余）。"""

        async with self._lock:
            connections = tuple(self._connections)
        # Delay serialization until the wire format is known. Never change the
        # event consumed by RunManager, the trace store or other connections.
        variants: dict[bool, dict] = {}
        frames: dict[bool, tuple[str, int]] = {}
        for connection in connections:
            if (
                connection not in self._connections
                or getattr(connection, "hub", self) is not self
                or getattr(connection, "is_closed", False)
            ):
                continue
            payload = params
            compact = False
            if isinstance(params, AgentEvent):
                compact = bool(
                    params.result and getattr(connection, "compact_results", False)
                )
                if compact not in variants:
                    variants[compact] = params.model_dump(
                        mode="json",
                        exclude={"result": COMPACT_OMIT} if compact else None,
                    )
                payload = variants[compact]
            if type(connection) is RpcConnection and connection.session is not None:
                # Share only the immutable bytes within this hub/broadcast.
                # Queue limits and authorization checks remain per connection.
                if compact not in frames:
                    frames[compact] = connection.encode_notification(method, payload)
                connection.enqueue_notification(frames[compact])
            else:
                await connection.send_notification(method, payload)
        # A producer can emit many deltas without otherwise yielding.
        if connections:
            await asyncio.sleep(0)

    @property
    def connection_count(self) -> int:
        return len(self._connections)


class RpcBroadcastEventHandler(AgentEventHandler):
    """把 AgentEvent 转成 JSON-RPC notification 广播（agent.event / run.status）。

    复用现有 AgentEvent，不新增第二套事件模型。终态 AgentEvent 额外推导
    run.status（realtime UI 需要）；cancel 等无 AgentEvent 的状态变化由
    RPC method 自行广播 run.status。
    """

    def __init__(self, hub: RpcHub) -> None:
        self._hub = hub

    async def emit(self, event: AgentEvent) -> None:
        await self._hub.broadcast("agent.event", event)
        status = _derived_run_status(event)
        if status is not None:
            params: dict[str, Any] = {"run_id": event.run_id, "status": status}
            if event.verification is not None:
                params["verification"] = event.verification.model_dump(mode="json")
            await self._hub.broadcast(
                "run.status",
                params,
            )


def _derived_run_status(event: AgentEvent) -> str | None:
    """从 AgentEvent 推导 Run 生命周期状态（覆盖 realtime 所需的主要变化）。"""

    if event.type is AgentEventType.AGENT_STARTED:
        return "running"
    if event.type is AgentEventType.AGENT_COMPLETED:
        return "completed"
    if event.type is AgentEventType.AGENT_FAILED:
        return "failed"
    return None


__all__ = ["RpcBroadcastEventHandler", "RpcHub"]
