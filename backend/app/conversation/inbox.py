"""Per-conversation input for the main agent.

The conversation execution lock still owns each load → run → save. This
shorter lock only serializes the two queues, step admission and turn closure.
Never wait for a model, tool or the execution lock while holding it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import Context
from time import time_ns

from app.agent.turn_input import bind_input
from app.models.types import AgentMode, Message

from .inputs import InboxItem
from .store import SQLiteConversationStore

Send = Callable[[InboxItem], Awaitable[None]]
logger = logging.getLogger("taskmind.conversation.inbox")


class LiveTurn:
    def __init__(self, box: Inbox, batch: list[InboxItem], mode: AgentMode) -> None:
        self.box = box
        self.mode = mode
        self.conversation_id = box.cid
        self.run_id: str | None = None
        self.initial = tuple(item.message() for item in batch[:-1])
        self.steered = bool(self.initial)
        self.closed = False
        self.parked = False
        self.committed = False
        self.completed = False
        self.batch = batch
        self.taken: list[InboxItem] = []
        self.before: dict[str, str] = {}

    def started(self, run_id: str) -> None:
        self.run_id = run_id
        self.box.revision += 1

    def _pending(self) -> bool:
        return (
            not self.closed
            and self.box.awake
            and any(item.mode is self.mode for item in self.box.steering)
        )

    async def admit(self) -> None:
        if self.batch:
            assert self.run_id
            await self.box.store.claim_inputs(
                self.conversation_id,
                self.run_id,
                self.batch,
                offset=0,
            )

    async def take(self, before: str | None = None) -> tuple[Message, ...]:
        async with self.box.lock:
            if not self._pending():
                return ()
            assert self.run_id
            items = [x for x in self.box.steering if x.mode is self.mode]
            self.box.steering = [
                x for x in self.box.steering if x.mode is not self.mode
            ]
            offset = max(1, len(self.batch)) + len(self.taken)
            self.taken.extend(items)
            self.steered = True
            if before:
                self.before[items[0].id] = before
            self.box.revision += 1
            await self.box.store.claim_inputs(
                self.conversation_id,
                self.run_id,
                items,
                offset=offset,
            )
            return tuple(item.message() for item in items)

    async def finish_if_empty(self) -> bool:
        # The same lock protects enqueue and promotion. A late direct steer
        # goes to the next turn, a late promotion leaves its row untouched.
        async with self.box.lock:
            if self._pending():
                return False
            self.closed = True
            return True

    async def seal(self, *, park: bool) -> None:
        async with self.box.lock:
            self.closed = True
            if park and not self.parked:
                self.parked = True
                self.box.park()

    @property
    def input_ids(self) -> tuple[str, ...]:
        return tuple(item.id for item in (*self.batch, *self.taken))


class Inbox:
    def __init__(self, cid: str, store: SQLiteConversationStore) -> None:
        self.cid = cid
        self.store = store
        self.lock = asyncio.Lock()
        self.revision = time_ns() // 1000
        self.queue: list[InboxItem] = []
        self.steering: list[InboxItem] = []
        self._loaded = False
        self._turn: LiveTurn | None = None
        self._batch: list[InboxItem] = []
        self._send: Send | None = None
        self.worker: asyncio.Task[None] | None = None
        self.stopping = False

    @property
    def awake(self) -> bool:
        return self._send is not None

    def park(self) -> None:
        self._send = None
        self.revision += 1

    async def stopped(self, run_id: str) -> None:
        # Keep a subsequent send even when the cancelled turn is still
        # writing its transcript after run.cancel has acknowledged the stop.
        async with self.lock:
            turn = self._turn
            if turn and turn.run_id == run_id and not turn.parked:
                turn.closed = turn.parked = True
                self.park()

    async def _load(self) -> None:
        if not self._loaded:
            pending = await self.store.pending_inputs(self.cid)
            self.queue = [item for steer, item in pending if not steer]
            self.steering = [item for steer, item in pending if steer]
            self._loaded = True

    def _snapshot(self) -> dict:
        turn = self._turn
        active = [item.display() for item in self._batch]
        if turn:
            for item in turn.taken:
                row = item.display()
                if item.id in turn.before:
                    row["before"] = turn.before[item.id]
                active.append(row)
        return {
            "revision": self.revision,
            "run_id": turn.run_id if turn else None,
            "mode": turn.mode.value if turn else None,
            "automatic": bool(turn and turn.batch),
            "paused": bool(self.queue or self.steering)
            and not (turn or self.worker or self._send),
            "active": active,
            "steering": [item.display() for item in self.steering],
            "queue": [item.display() for item in self.queue],
        }

    async def command(
        self,
        action: str,
        send: Send,
        *,
        item: InboxItem | None = None,
        item_id: str | None = None,
        content: str | None = None,
        run_id: str | None = None,
        steer: bool = False,
    ) -> dict:
        async with self.lock:
            if self.stopping:
                raise ValueError("会话正在关闭。")
            await self._load()
            turn = self._turn
            live = bool(
                turn
                and turn.run_id
                and not turn.closed
                and (run_id is None or run_id == turn.run_id)
            )
            if action == "list":
                return self._snapshot()
            if action == "enqueue":
                assert item is not None
                immediate = bool(steer and live and turn and item.mode is turn.mode)
                if not await self.store.enqueue_input(self.cid, item, immediate):
                    return self._snapshot()
                (self.steering if immediate else self.queue).append(item)
                self._send = send
            elif action == "resume":
                self._send = send
            elif action in ("steer", "steer_all"):
                if not live or not run_id or not turn:
                    raise ValueError("本轮已停止接收插话，排队消息保持原位。")
                items = [
                    x for x in self.queue if action == "steer_all" or x.id == item_id
                ]
                if not items:
                    raise ValueError("排队消息已处理，请刷新队列。")
                if any(x.delivery_requirement for x in items):
                    raise ValueError("已确认交付要求的消息需独立执行。")
                if any(x.mode is not turn.mode for x in items):
                    raise ValueError("规划与普通模式的消息需分轮执行。")
                await self.store.update_inputs(self.cid, items, "steer")
                self.queue = [x for x in self.queue if x not in items]
                self.steering.extend(items)
                self._send = send
            else:
                await self._edit(action, item_id, content)
            self.revision += 1
            self._wake()
            return self._snapshot()

    async def _edit(
        self,
        action: str,
        item_id: str | None,
        content: str | None,
    ) -> None:
        for pending in (self.queue, self.steering):
            for i, item in enumerate(pending):
                if item.id != item_id:
                    continue
                if action == "remove":
                    await self.store.update_inputs(self.cid, [item], action)
                    pending.pop(i)
                else:
                    assert action == "edit" and content
                    edited = item.model_copy(
                        update={
                            "content": content,
                            "delivery_requirement": None,
                        }
                    )
                    await self.store.update_inputs(self.cid, [edited], action)
                    pending[i] = edited
                return
        raise ValueError("消息已处理，请刷新队列。")

    @asynccontextmanager
    async def turn(
        self,
        mode: AgentMode,
        *,
        resume: Send | None = None,
    ) -> AsyncIterator[LiveTurn]:
        async with self.lock:
            if resume:
                await self._load()
                self._send = resume
            batch = self._batch if asyncio.current_task() is self.worker else []
            turn = self._turn = LiveTurn(self, batch, mode)
        try:
            with bind_input(turn):
                yield turn
        finally:
            async with self.lock:
                turn.closed = True
                self._turn = None
                if not turn.completed and not turn.parked:
                    # User stop, failure or interruption parks unconsumed work.
                    self._send = None
                if turn.committed and turn.batch:
                    self._batch = []
                if not turn.committed and turn.taken:
                    self._loaded = False
                self.revision += 1
                self._wake()

    def _wake(self) -> None:
        if not (self.steering or self.queue):
            self._send = None
        if self.stopping or self._turn or self.worker or not self._send:
            return
        # A follow-up has its own preference, team, approval and budget scopes.
        self.worker = asyncio.create_task(self._drive(), context=Context())

    async def _drive(self) -> None:
        try:
            while True:
                async with self.lock:
                    send = self._send
                    if not send or self.stopping or self._turn:
                        return
                    # Resuming a stopped plan must not turn its pending
                    # instructions into a normal-mode tool request.
                    if self.steering:
                        mode = self.steering[0].mode
                        self._batch = [x for x in self.steering if x.mode is mode]
                        self.steering = [x for x in self.steering if x.mode is not mode]
                    if self.queue and (
                        not self._batch or self.queue[0].mode is self._batch[0].mode
                    ):
                        self._batch.append(self.queue.pop(0))
                    if not self._batch:
                        return
                    self.revision += 1
                # All retained steers precede at most one queued prompt.
                await send(self._batch[-1])
                if self._batch:
                    # Dispatch did not reach the transcript commit.
                    return
        except Exception as exc:
            logger.warning("Queued input paused (%s)", type(exc).__name__)
        finally:
            async with self.lock:
                self.worker = None
                if self._batch:
                    self._batch = []
                    self._send = None
                    self._loaded = False
                    await self._load()
                self.revision += 1
                self._wake()


class ConversationInboxes:
    def __init__(self, store: SQLiteConversationStore) -> None:
        self.store = store
        self._boxes: dict[str, Inbox] = {}
        self.closed = False

    @property
    def busy(self) -> bool:
        return any(
            box.worker or box._turn or box.lock.locked() for box in self._boxes.values()
        )

    def get(self, cid: str) -> Inbox:
        if cid not in self._boxes:
            self._boxes[cid] = Inbox(cid, self.store)
            self._boxes[cid].stopping = self.closed
        return self._boxes[cid]

    def forget(self, cid: str) -> None:
        box = self._boxes.pop(cid, None)
        if box:
            box.stopping = True

    async def close(self) -> None:
        self.closed = True
        workers = []
        for box in self._boxes.values():
            box.stopping = True
            if box.worker:
                workers.append(box.worker)
        await asyncio.gather(*workers, return_exceptions=True)
        self._boxes.clear()
