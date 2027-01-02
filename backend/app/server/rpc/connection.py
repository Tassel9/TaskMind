"""RpcConnection：单条 WebSocket 的双向 JSON-RPC 通道。

关键点：
- receive loop 对每条消息创建独立 asyncio task 处理，长请求
  （如 conversation.send 执行 30 秒）不阻塞后续消息接收 —— 同一个 Desktop
  在 Agent 执行过程中仍能发 run.cancel；
- 每个连接用独立的有界 FIFO 串行发送通知和回执，广播不等待网络写入；
- Desktop 断开 ≠ Run 取消：连接断开只停止发送，不会取消已启动的 Agent Run，
  Run 只能通过 RunManager.cancel() 显式取消。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.agent.result import AgentResult

from .dispatcher import RpcContext, RpcDispatcher
from .protocol import COMPACT_OMIT, JSONRPC_VERSION, JsonRpcError, parse_message

if TYPE_CHECKING:
    from app.application import Application
    from app.server.governed.session import ServerSession
    from app.server.governed.workspace import GovernedWorkspace

    from .hub import RpcHub

logger = logging.getLogger("taskmind.server.rpc.connection")


def _to_jsonable(obj: Any) -> Any:
    """把 pydantic 模型（含嵌套）递归转成纯 JSON 结构。"""

    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, tuple):
        return [_to_jsonable(item) for item in obj]
    if isinstance(obj, list):
        return [_to_jsonable(item) for item in obj]
    if isinstance(obj, dict):
        return {key: _to_jsonable(value) for key, value in obj.items()}
    return obj


class RpcConnection:
    """一条 WS /rpc 连接：接收请求/通知，发送响应/通知。"""

    # Include the frame currently being written. Keep room for a large
    # legacy transcript while bounding bursts of small streaming events.
    MAX_FRAMES = 512
    MAX_BYTES = 32 * 1024 * 1024
    WRITE_TIMEOUT = 10.0

    def __init__(
        self,
        websocket: WebSocket,
        dispatcher: RpcDispatcher,
        application: Application | GovernedWorkspace,
        hub: RpcHub,
        *,
        desktop_session: str | None = None,
        session: ServerSession | None = None,
    ) -> None:
        self.compact_results = False
        self.desktop_session = desktop_session
        self.session = session
        if session is not None:
            # Server clients can catch up from job.events. Reserve enough room
            # for the largest job.list but limit each stalled subscription.
            self.MAX_FRAMES = 128
            self.MAX_BYTES = 4 * 1024 * 1024
        self.connector_requests: set[asyncio.Task[Any]] = set()
        self._websocket = websocket
        self._dispatcher = dispatcher
        self._application = application
        self._hub = hub
        self._outbox: deque[tuple[str, int, asyncio.Future[None] | None]] = deque()
        self._pending_bytes = 0
        self._writing = False
        self._writer: asyncio.Task[None] | None = None
        self._closing: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def application(self) -> Application | GovernedWorkspace:
        return self._application

    @property
    def hub(self) -> RpcHub:
        return self._hub

    @property
    def is_closed(self) -> bool:
        return self._closed

    def switch_workspace(self, application: Application, hub: RpcHub) -> None:
        """Move this desktop connection while existing requests retain their app."""
        if self.desktop_session:
            self._application.connectors.clear_session(self.desktop_session)
            self.desktop_session = uuid4().hex
        # Keep request-ID replies for callers bound to the old workspace.
        # Drop its queued notifications. A write already on the wire finishes
        # before the switch response, which shares this connection's FIFO.
        pending = deque()
        for index, frame in enumerate(self._outbox):
            _, size, done = frame
            if done is not None or (index == 0 and self._writing):
                pending.append(frame)
            else:
                self._pending_bytes -= size
        self._outbox = pending
        self._application = application
        self._hub = hub

    async def reconnect(self) -> None:
        await self.disconnect(code=1012)

    async def disconnect(self, *, code: int) -> None:
        if not self._closed:
            self._stop_sending()
            await self._disconnect(code=code)

    # ------------------------------------------------------------------
    # 接收循环
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """接收循环：每条消息独立 task，立即回到 receive。"""

        try:
            while not self._closed:
                text = await self._websocket.receive_text()
                if self._closed:
                    break
                if self.session and len(self._tasks) >= 32:
                    self._fail_connection("too many concurrent requests")
                    break
                task = asyncio.create_task(self._handle_message(text))
                del text  # 空闲连接不长期持有上一帧的原始凭据或其他私有输入。
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        except WebSocketDisconnect:
            pass
        finally:
            self._stop_sending()
            if self._writer:
                await asyncio.gather(self._writer, return_exceptions=True)
            if self.desktop_session:
                self.application.connectors.clear_session(self.desktop_session)
                for request in tuple(self.connector_requests):
                    request.cancel()
                await asyncio.gather(*self.connector_requests, return_exceptions=True)
            # 不取消已启动的 task（长 Agent Run 会继续执行，仅停止发送）。

    async def finish_requests(self) -> None:
        """Let accepted work finish before releasing its stores."""
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def check_session(self) -> bool:
        if self.session is None:
            return True
        try:
            if await self.session.active():
                return True
        except Exception:
            # Storage failure is temporary. Do not log credentials or confuse
            # a disconnected identity store with an expired login.
            await self.disconnect(code=1013)
            return False
        await self.disconnect(code=1008)
        return False

    async def _handle_message(self, text: str) -> None:
        if not await self.check_session():
            return
        parsed = parse_message(text)
        del text
        if parsed.error is not None:
            await self.send_error(parsed.id, parsed.error)
            return
        ctx = RpcContext(self._application, self, request_id=parsed.id)
        if parsed.notification is not None:
            await self._dispatch_notification(
                parsed.notification.method,
                parsed.notification.params,
                ctx,
            )
            return
        assert parsed.request is not None
        request = parsed.request
        try:
            result = await self._dispatcher.dispatch(
                request.method,
                request.params,
                ctx,
            )
        except JsonRpcError as exc:
            await self.send_error(request.id, exc)
            return
        await self.send_response(request.id, result)

    async def _dispatch_notification(
        self,
        method: str,
        params: dict[str, Any],
        ctx: RpcContext,
    ) -> None:
        try:
            await self._dispatcher.dispatch(method, params, ctx)
        except JsonRpcError:
            pass  # 通知无需响应
        except Exception:  # noqa: BLE001
            logger.exception("rpc notification %r failed", method)

    # ------------------------------------------------------------------
    # 发送（串行）
    # ------------------------------------------------------------------

    def _release_frame(self) -> None:
        _, size, done = self._outbox.popleft()
        self._pending_bytes -= size
        if done is not None and not done.done():
            done.set_result(None)

    def _stop_sending(self) -> None:
        self._closed = True
        if self._writer and self._writer is not asyncio.current_task():
            self._writer.cancel()
        while self._outbox:
            self._release_frame()

    def _fail_connection(self, reason: str) -> None:
        if self._closed:
            return
        logger.warning(
            "Closing RPC connection (%s, %d pending bytes)", reason, self._pending_bytes
        )
        self._stop_sending()
        self._closing = asyncio.create_task(self._disconnect())

    async def _disconnect(self, *, code: int = 1013) -> None:
        await self._hub.unregister(self)
        # Finish cancelling the in-flight send before writing the close frame.
        if self._writer:
            await asyncio.gather(self._writer, return_exceptions=True)
        with suppress(Exception):
            async with asyncio.timeout(2):
                await self._websocket.close(code=code)

    async def _drain(self) -> None:
        try:
            while self._outbox:
                self._writing = True
                try:
                    async with asyncio.timeout(self.WRITE_TIMEOUT):
                        # Re-check queued notifications as well as direct replies.
                        if self.session and not await self.session.active():
                            self._fail_connection("session expired")
                            return
                        await self._websocket.send_text(self._outbox[0][0])
                finally:
                    self._writing = False
                self._release_frame()
        except TimeoutError:
            self._fail_connection("write timeout")
        except Exception:  # noqa: BLE001 - isolate transport errors
            self._fail_connection("write failed")
        finally:
            self._writer = None

    @staticmethod
    def encode_notification(method: str, params: Any) -> tuple[str, int]:
        text = json.dumps(
            {
                "jsonrpc": JSONRPC_VERSION,
                "method": method,
                "params": _to_jsonable(params),
            },
            ensure_ascii=False,
        )
        return text, len(text.encode("utf-8"))

    def enqueue_notification(self, frame: tuple[str, int]) -> None:
        self._enqueue(*frame, None)

    def _enqueue(self, text: str, size: int, done: asyncio.Future[None] | None) -> None:
        if self._closed:
            return
        if (
            len(self._outbox) >= self.MAX_FRAMES
            or self._pending_bytes + size > self.MAX_BYTES
        ):
            self._fail_connection("outbox full")
            return
        # A reply waits for its own write. Broadcasts only enqueue, so a slow
        # subscriber cannot hold a producer or another client's cancel RPC.
        self._outbox.append((text, size, done))
        self._pending_bytes += size
        if self._writer is None:
            self._writer = asyncio.create_task(self._drain())

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        text = json.dumps(_to_jsonable(payload), ensure_ascii=False)
        done = asyncio.get_running_loop().create_future()
        self._enqueue(text, len(text.encode("utf-8")), done)
        if not self._closed:
            await done

    async def send_response(self, request_id: str | int, result: Any) -> None:
        if self.compact_results and isinstance(result, dict):
            run_result = result.get("result")
            if isinstance(run_result, AgentResult):
                result = {
                    **result,
                    "result": run_result.model_dump(mode="json", exclude=COMPACT_OMIT),
                }
        await self._send(
            {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}
        )

    async def send_error(
        self,
        request_id: str | int | None,
        error: JsonRpcError,
    ) -> None:
        await self._send(
            {
                "jsonrpc": JSONRPC_VERSION,
                "id": request_id,
                "error": error.to_body(),
            }
        )

    async def send_notification(self, method: str, params: Any) -> None:
        if not self._closed:
            self.enqueue_notification(self.encode_notification(method, params))


__all__ = ["RpcConnection"]
