"""条件跟进不启动对话，不发邮件。桌面领取后以通知 ID 确认接收。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.connectors.gmail import GmailError
from app.connectors.service import ConnectorService
from app.connectors.store import ConnectorError, now

from .delivery import DeliveryReviews
from .goals import MandateGoals
from .resources import CHECK_SLOTS, Budget
from .store import SCAN_PERIOD, MandateStore

if TYPE_CHECKING:
    from app.task.dependencies import TaskDependencies

logger = logging.getLogger(__name__)
_READ_ERRORS = (ConnectorError, GmailError, OSError)
_POLL_SECONDS = SCAN_PERIOD.total_seconds()


class MandateService:
    def __init__(
        self, connectors: ConnectorService, *, clock: Callable[[], datetime] = now
    ) -> None:
        self.connectors = connectors
        self.store = MandateStore(connectors.store, lambda: clock().astimezone(UTC))
        self._worker: asyncio.Task[None] | None = None
        self._scan_lock = asyncio.Lock()
        self.foreground = True
        self.goals = MandateGoals(self.store)
        self.reviews: DeliveryReviews | None = None

    async def initialize(self, *, tasks: TaskDependencies | None = None) -> None:
        self.reviews = DeliveryReviews(self.store, tasks) if tasks else None
        await self.store.initialize(disable_reviews=self.reviews is None)

    def require_reviews(self) -> DeliveryReviews:
        if not self.reviews:
            raise ConnectorError("本机已关闭交付跟进。")
        return self.reviews

    async def open_target(self, mid: str, version: int) -> dict | None:
        if await self.store.opened(mid, version) and self.reviews:
            return await self.reviews.open_target(mid, version)
        return None

    async def start(self) -> None:
        """由已经持有本机数据库执行权的宿主启动。"""
        if not self._worker or self._worker.done():
            await self.store.recover()
            self._worker = asyncio.create_task(self._run(), name="mandate-checks")

    async def stop(self) -> None:
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            next_poll = loop.time() + _POLL_SECONDS
            try:
                if self.foreground:
                    await self.scan()
            except Exception as exc:
                # 不记录来源参数、对象标识或第三方异常原文。
                logger.error("Mandate scan failed (%s)", type(exc).__name__)
            await asyncio.sleep(max(0, next_poll - loop.time()))

    async def create(
        self,
        grant_id: str,
        *,
        due_at: datetime,
        until: datetime,
        timezone: str,
        timing: dict | None = None,
        budget: Budget | None = None,
    ) -> dict[str, Any]:
        return await self.store.create(
            grant_id, due_at, until, timezone, timing, budget=budget
        )

    async def update(
        self,
        mandate_id: str,
        version: int,
        action: str,
        *,
        due_at: datetime | None = None,
        until: datetime | None = None,
        timezone: str | None = None,
        timing: dict | None = None,
    ) -> dict[str, Any]:
        if action == "reschedule":
            saved = await self.store.review(mandate_id, version)
            if saved:
                return await self.require_reviews().reschedule(
                    mandate_id,
                    version,
                    saved,
                    due_at=due_at,
                    until=until,
                    timezone=timezone,
                    timing=timing,
                )
        return await self.store.update(
            mandate_id, version, action, due_at, until, timezone, timing
        )

    async def list(self) -> list[dict[str, Any]]:
        return await self.store.list()

    async def opportunities(self) -> list[dict[str, Any]]:
        return await self.store.list(opportunities=True)

    async def invalidate(
        self, grant_id: str, event_id: str, object_version: int
    ) -> bool:
        return await self.store.invalidate(grant_id, event_id, object_version)

    async def _observe(self, claim: dict[str, Any]) -> None:
        if claim["provider"] == "delivery":
            await self.require_reviews().run(claim)
            return

        async def check(db) -> None:
            await self.store.check_active(db, claim)

        try:
            await self.store.begin_read(claim)
        except ConnectorError:
            return
        try:
            # 包含等待同一账号上的手动核对时间。总时限短于认领租约。
            async with asyncio.timeout(self.store.read_timeout(claim)):
                fact = await self.connectors.observe(
                    claim["grant_id"], background=True, check=check
                )
        except _READ_ERRORS:
            # 撤权、过期、旧版本都会在 decide 事务内被拒绝。
            fact = {
                "status": "unknown",
                "reason": "暂时无法完成核对，请检查来源连接。",
                "observed_at": self.store.clock().isoformat(),
            }
        await self.store.decide(claim, fact)

    async def _check(self, mid: str, version: int) -> None:
        try:
            claim = await self.store.claim(mid, version)
            if claim:
                await self._observe(claim)
        except Exception as exc:
            # 未知故障只影响当前项，原认领按租期恢复。不能让任务组取消其他检查。
            logger.error("Mandate check failed (%s)", type(exc).__name__)

    async def scan(self) -> None:
        """保持最多四项在途。同一连接等待的检查不占用其他连接的执行位。"""
        loop = asyncio.get_running_loop()
        busy: dict[str, asyncio.Task[None]] = {}
        deadlines: dict[str, str] = {}
        async with self._scan_lock, asyncio.TaskGroup() as group:
            queue = []
            refresh_at = loop.time()
            while True:
                # 慢查询尚在等待时，仍按轮询周期接纳新到期和改约的检查。
                if loop.time() >= refresh_at:
                    stamp = self.store.clock().isoformat()
                    queue = await self.store.due()
                    refresh_at = loop.time() + _POLL_SECONDS
                    # 休眠或调时可能让业务时钟早于单调超时越过窗口。
                    # 此时 due 已将超窗项关闭。只中断连接器，不中断交付写入。
                    for src, until in deadlines.items():
                        if until <= stamp and not busy[src].cancelling():
                            busy[src].cancel()
                while len(busy) < CHECK_SLOTS:
                    for index, (mid, version, source, until) in enumerate(queue):
                        if source not in busy:
                            queue.pop(index)
                            if until:
                                deadlines[source] = until
                            busy[source] = group.create_task(self._check(mid, version))
                            break
                    else:
                        break
                if not busy:
                    return
                done, _ = await asyncio.wait(
                    busy.values(),
                    timeout=max(0, refresh_at - loop.time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for src in tuple(busy):
                    if busy[src] in done:
                        del busy[src]
                        deadlines.pop(src, None)

    async def pull(self) -> list[dict[str, Any]]:
        item = await self.store.take()
        if item and item["provider"] == "delivery":
            item = await self.require_reviews().run(item, dispatch=True)
        elif item and item["lease"]:
            await self._observe(item)
            item = await self.store.take(item["notification_id"])
        if not item or item["lease"]:
            return []
        if item["status"] == "unknown":
            body = "暂时无法核实进展，请打开 TaskMind 查看。"
        elif item["provider"] == "delivery":
            body = "有一份交付需要重新核对，请打开 TaskMind 查看。"
        elif item["provider"] == "gmail":
            body = "原会话中还没查到对应回复，请打开 TaskMind 查看。"
        elif item["provider"] == "qqmail":
            body = "QQ 邮箱的已发送邮件中还没查到对应回复，请打开 TaskMind 查看。"
        else:
            body = "尚未查到约定的非空文件，请打开 TaskMind 查看。"
        return [
            {
                "notification_id": item["notification_id"],
                "mandate_id": item["id"],
                "version": item["version"],
                "provider": item["provider"],
                "status": item["status"],
                "title": "TaskMind 跟进提醒",
                "body": body,
            }
        ]

    async def ack(self, notification_id: str, channel: str | None = None) -> None:
        await self.store.ack(notification_id, channel)
