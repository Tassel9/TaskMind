"""一次条件跟进不启动对话，不发邮件。桌面领取后以通知 ID 确认接收。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.connectors.gmail import GmailError
from app.connectors.service import ConnectorService
from app.connectors.store import ConnectorError, now

from .store import MandateStore

logger = logging.getLogger(__name__)
_READ_ERRORS = (ConnectorError, GmailError, OSError)


class MandateService:
    def __init__(
        self, connectors: ConnectorService, *, clock: Callable[[], datetime] = now
    ) -> None:
        self.connectors = connectors
        self.store = MandateStore(connectors.store, lambda: clock().astimezone(UTC))
        self._worker: asyncio.Task[None] | None = None

    async def initialize(self) -> None:
        await self.store.initialize()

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
        while True:
            try:
                await self.scan()
            except Exception as exc:
                # 不记录来源参数、对象标识或第三方异常原文。
                logger.error("Mandate scan failed (%s)", type(exc).__name__)
            await asyncio.sleep(5)

    async def create(
        self,
        grant_id: str,
        *,
        due_at: datetime,
        until: datetime,
        timezone: str,
        timing: dict | None = None,
    ) -> dict[str, Any]:
        return await self.store.create(grant_id, due_at, until, timezone, timing)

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
        async def check(db) -> None:
            await self.store.check_active(db, claim)

        try:
            # 包含等待同一账号上的手动核对时间。总时限短于认领租约。
            async with asyncio.timeout(50):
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
        claim = await self.store.claim(mid, version)
        if claim:
            await self._observe(claim)

    async def scan(self) -> None:
        due = await self.store.due()
        for offset in range(0, len(due), 4):
            async with asyncio.TaskGroup() as group:
                for mid, version in due[offset : offset + 4]:
                    group.create_task(self._check(mid, version))

    async def pull(self) -> list[dict[str, Any]]:
        item = await self.store.take()
        if item and item["lease"]:
            await self._observe(item)
            item = await self.store.take(item["notification_id"])
        if not item or item["lease"]:
            return []
        if item["status"] == "unknown":
            body = "暂时无法核实进展，请打开 TaskMind 查看。"
        elif item["provider"] == "gmail":
            body = "原会话中还没查到对应回复，请打开 TaskMind 查看。"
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

    async def ack(self, notification_id: str) -> None:
        await self.store.ack(notification_id)
