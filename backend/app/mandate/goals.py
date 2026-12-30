"""每个持续目标绑定一份对象授权，所有核对窗口由用户一次确认。"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC
from uuid import uuid4

import aiosqlite
from pydantic import AwareDatetime, BaseModel, ConfigDict

from app.connectors.store import ConnectorError

from .resources import Budget, bind_budget, read_budget, shared_budget
from .store import MandateStore

_LABEL = re.compile(r"[a-zA-Z0-9\u3400-\u9fff ，。！？、：（）【】《》“”‘’_+-]{1,40}")


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    due_at: AwareDatetime
    until: AwareDatetime


class MandateGoals:
    def __init__(self, store: MandateStore):
        self.store = store

    async def create(
        self,
        grant_id: str,
        label: str,
        timezone: str,
        windows: list[Window],
        budget: Budget | None = None,
    ) -> dict:
        label = label.strip()
        if not _LABEL.fullmatch(label) or not any(c.isalnum() for c in label):
            raise ConnectorError("请用 1 至 40 字简短标签，不要填写路径或邮箱。")
        if not 2 <= len(windows) <= 30:
            raise ConnectorError("请确认 2 至 30 个核对时间窗。")
        goal_id = uuid4().hex
        async with self.store.store.transaction() as db:
            try:
                await db.execute(
                    "INSERT INTO mandate_goals(id,grant_id,label,created_at) "
                    "VALUES(?,?,?,?)",
                    (goal_id, grant_id, label, self.store.clock().isoformat()),
                )
            except aiosqlite.IntegrityError:
                raise ConnectorError("该授权已有持续委托，请先停止原委托。") from None
            previous = None
            for window in windows:
                if previous and window.due_at.astimezone(UTC) < previous:
                    raise ConnectorError("请按时间先后指定互不重叠的核对窗口。")
                previous = window.until.astimezone(UTC)
                mid = uuid4().hex
                await self.store._insert(
                    db, mid, 1, grant_id, window.due_at, window.until, timezone, None
                )
                await db.execute(
                    "INSERT INTO mandate_goal_members(goal_id,mandate_id) VALUES(?,?)",
                    (goal_id, mid),
                )
                await bind_budget(db, mid, goal_id=goal_id, budget=budget)
            return await self._one(db, goal_id)

    async def update(self, goal_id: str, action: str) -> dict:
        async with self.store.store.transaction() as db:
            await self.store.finish_goal(db, goal_id, action)
            return await self._one(db, goal_id)

    async def _one(self, db, goal_id):
        checks = await self.store.current(db, goal_id)
        if not checks:
            raise ConnectorError("持续委托不存在，请刷新。")
        goals = await self._goals(db, checks, self.store.clock(), goal_id)
        return goals[0]

    async def snapshot(self) -> dict:
        """桌面一次读事务内查看所有时点、目标终态和当日额度。"""
        async with aiosqlite.connect(self.store.store.database) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN")
            now = self.store.clock()
            checks = await self.store.current(db)
            return {
                "mandates": checks,
                "goals": await self._goals(db, checks, now),
                "budget": await shared_budget(db, now),
            }

    @staticmethod
    async def _goals(db, checks, now, goal_id=None):
        goals = await db.execute_fetchall(
            "SELECT * FROM mandate_goals WHERE (? IS NULL OR id=?) "
            "ORDER BY created_at DESC,id",
            (goal_id, goal_id),
        )
        members, history = defaultdict(list), defaultdict(list)
        for check in checks:
            if gid := check.get("goal_id"):
                members[gid].append(check)
        rows = await db.execute_fetchall(
            "SELECT goal_id,h.mandate_id,h.status,h.checked_at,"
            "h.observed_at,h.source_at "
            "FROM mandate_goal_history h JOIN mandate_goal_members USING(mandate_id) "
            "WHERE (? IS NULL OR goal_id=?) ORDER BY h.sequence",
            (goal_id, goal_id),
        )
        for row in rows:
            fact = dict(row)
            history[fact.pop("goal_id")].append(fact)
        result = []
        for row in goals:
            gid = row["id"]
            result.append(
                dict(
                    row,
                    state="finished" if row["stop_reason"] else "active",
                    provider=members[gid][0]["provider"],
                    checks=members[gid],
                    history=history[gid],
                    budget=await read_budget(db, gid, now),
                )
            )
        return result
