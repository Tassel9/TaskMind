"""一次性、由桌面确认的交付复核。任务锁总在短 SQLite 写事务外层。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.connectors.store import ConnectorError

from .store import MandateStore

if TYPE_CHECKING:
    from app.task.dependencies import TaskDependencies, TaskRef


def _digest(scope: dict) -> str:
    data = json.dumps(scope, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _preview(scope: dict) -> dict:
    # 客户端不用保管内部指纹、发布记录或完整的授权关系。
    fields = ("task_id", "conversation_id", "expected_revision", "path")
    versions = ("version", "input_path", "input_version")
    return {
        "target": scope["target"],
        "scope_id": _digest(scope),
        "items": [{k: item[k] for k in fields + versions} for item in scope["items"]],
        "dependents": [
            {k: dep[k] for k in fields} for dep in scope.get("dependents", [])
        ],
    }


class DeliveryReviews:
    def __init__(self, store: MandateStore, tasks: TaskDependencies):
        self.store = store
        self.tasks = tasks

    async def _scope(self, target: TaskRef) -> dict:
        try:
            return await self.tasks.preview_review(target)
        except (ValueError, KeyError, OSError):
            raise ConnectorError("请先确认任务和依赖仍有有效的验收版本。") from None

    async def preview(self, target: TaskRef) -> dict:
        return _preview(await self._scope(target))

    async def create(
        self, target: TaskRef, scope_id: str, approved: list[str], **schedule: Any
    ) -> dict:
        scope = await self._scope(target)
        names = {t["task_id"] for t in scope["items"] + scope.get("dependents", [])}
        if (
            scope_id != _digest(scope)
            or set(approved) != names
            or len(approved) != len(names)
        ):
            raise ConnectorError("请按最新交付版本逐项确认核对范围。")
        async with self.tasks.review_fence(scope) as valid:
            if not valid:
                raise ConnectorError("交付版本已更新，请重新确认。")
            return await self.store.create(uuid4().hex, scope=scope, **schedule)

    async def reschedule(self, mid, version, saved, **schedule):
        scope, observation = saved
        async with self.tasks.review_fence(scope, observation) as valid:
            if not valid:
                raise ConnectorError("交付已变更，请重新授权。")
            return await self.store.update(
                mid, version, "reschedule", scope=scope, **schedule
            )

    async def open_target(self, mid, version):
        saved = await self.store.review(mid, version)
        if saved:
            target = await self.tasks.current_review_target(*saved)
            if target:
                return target.model_dump(mode="json")
        return None

    async def run(self, claim, *, dispatch=False):
        """真正读文件前和局部提交前检查认领。领取前再次检查任务归属与授权。"""
        saved = await self.store.review(claim["id"], claim["version"])
        if not saved:
            await self.store.cancel_review(claim)
            return None
        scope, previous = saved

        async def guard():
            await self.store.guard_review(claim)

        try:
            await guard()
            # 记录先于任务文件修改落库。恢复时继续同一次失效传播，不读新版正文。
            staged = previous is not None and previous["status"] == "unsatisfied"
            if staged:
                fact = previous
            else:
                await self.store.begin_read(claim)
                try:
                    async with asyncio.timeout(self.store.read_timeout(claim)):
                        fact = await self.tasks.observe_review(scope, guard)
                except OSError:
                    fact = {
                        "status": "unknown",
                        "reason": "暂时无法核实交付版本，请稍后复核。",
                        "affected": [],
                        "changed": [],
                    }
                fact["observed_at"] = self.store.clock().isoformat()
                if fact["status"] == "revoked":
                    await self.store.cancel_review(claim)
                    return None
                if fact["status"] == "unsatisfied":
                    await self.store.guard_review(claim, stage=fact)

            if fact["status"] == "unsatisfied":
                if not await self.tasks.apply_review(scope, fact, guard):
                    await self.store.cancel_review(claim)
                    return None
            async with self.tasks.review_fence(scope, fact) as valid:
                if not valid:
                    await self.store.cancel_review(claim)
                    return None
                return await self.store.decide(
                    claim,
                    fact,
                    dispatch=dispatch,
                    # 失效证据在 guard_review 登记，恢复和改约均不重复计数。
                    reread=fact["status"] != "unsatisfied",
                )
        except ConnectorError:
            # 停止、撤权、改期及旧租约回包均不得恢复旧记录。
            await self.store.cancel_review(claim)
            return None
