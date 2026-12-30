"""Automation 的 SQLite 持久化存储。

与 Conversation / Checkpoint / Trace / Run 共用同一个 ``taskmind.db``，
使用 ``automations`` 和在途时点 ``automation_claims``，写入使用事务。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import aiosqlite

from app.conversation import DEFAULT_DATABASE_PATH
from app.run import occurrences

from .models import Automation, AutomationStatus, Schedule

# Automation 状态机（终态不可再转换）：
#   ACTIVE   → PAUSED / COMPLETED / CANCELLED
#   PAUSED   → ACTIVE / CANCELLED
#   COMPLETED → （无）
#   CANCELLED → （无）
_AUTOMATION_TRANSITIONS: dict[AutomationStatus, frozenset[AutomationStatus]] = {
    AutomationStatus.ACTIVE: frozenset(
        {
            AutomationStatus.PAUSED,
            AutomationStatus.COMPLETED,
            AutomationStatus.CANCELLED,
        }
    ),
    AutomationStatus.PAUSED: frozenset(
        {
            AutomationStatus.ACTIVE,
            AutomationStatus.CANCELLED,
        }
    ),
    AutomationStatus.COMPLETED: frozenset(),
    AutomationStatus.CANCELLED: frozenset(),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS automations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL,
    conversation_id TEXT,
    status TEXT NOT NULL,
    schedule_json TEXT NOT NULL,
    next_run_at TEXT,
    last_run_at TEXT,
    last_run_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_automations_status_updated
ON automations(status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_automations_conversation
ON automations(conversation_id, updated_at DESC);
"""


class SQLiteAutomationStore:
    """持久化 Automation，支持按状态 / 会话简单过滤。"""

    def __init__(self, database_path: str | Path = DEFAULT_DATABASE_PATH) -> None:
        self.database_path = Path(database_path).expanduser().resolve()

    async def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as database:
            await database.executescript(_SCHEMA)
            await database.executescript(occurrences.SCHEMA)
            await database.commit()

    async def claim(self, automation_id: str, scheduled_for: datetime) -> str | None:
        """只认领当前约定时点。并发者和迟到的旧回调都不能推进下一次。"""

        token = uuid4().hex
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            cursor = await database.execute(
                """
                INSERT INTO automation_claims(automation_id, scheduled_for, claim_id)
                SELECT id, next_run_at, ? FROM automations
                WHERE id = ? AND next_run_at = ? AND status = 'active'
                ON CONFLICT (automation_id, scheduled_for)
                DO UPDATE SET claim_id = excluded.claim_id WHERE claim_id IS NULL
                """,
                (token, automation_id, scheduled_for.astimezone(UTC).isoformat()),
            )
            await database.commit()
            return token if cursor.rowcount == 1 else None

    async def reopen_claims(self) -> set[tuple[str, datetime]]:
        """独占恢复时接续未执行的时点，已启动的 Run 只补回写。"""

        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            if await database.execute_fetchall(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'"
            ):
                # 也识别升级前在创建与回写之间中断、没有认领行的旧 Run。
                rows = await database.execute_fetchall(
                    """
                    SELECT a.id, r.run_id, COALESCE(r.triggered_at, r.created_at) AS at
                    FROM automations a JOIN runs r
                      ON r.source = 'automation' AND r.source_id = a.id
                     AND r.scheduled_for = a.next_run_at
                    WHERE a.status IN ('active', 'paused') AND r.status != 'pending'
                    ORDER BY r.created_at, r.run_id
                    """
                )
                await database.executemany(
                    """
                    UPDATE automations SET last_run_id = ?, last_run_at = ?,
                        next_run_at = NULL, updated_at = ?
                    WHERE id = ? AND next_run_at IS NOT NULL
                    """,
                    ((r["run_id"], r["at"], _now(), r["id"]) for r in rows),
                )
            await database.execute(
                """
                DELETE FROM automation_claims WHERE NOT EXISTS (
                    SELECT 1 FROM automations a
                    WHERE a.id = automation_claims.automation_id
                      AND a.next_run_at = automation_claims.scheduled_for
                      AND a.status IN ('active', 'paused')
                )
                """
            )
            await database.execute("UPDATE automation_claims SET claim_id = NULL")
            slots = await database.execute_fetchall(
                "SELECT automation_id, scheduled_for FROM automation_claims"
            )
            await database.commit()
        return {(r[0], _parse_datetime(r[1])) for r in slots}

    async def create(
        self,
        *,
        title: str,
        prompt: str,
        conversation_id: str | None,
        schedule: Schedule,
        next_run_at: datetime,
    ) -> Automation:
        """创建一个 ACTIVE Automation。"""

        automation_id = uuid4().hex
        now = _now()
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            await database.execute(
                """
                INSERT INTO automations (
                    id, title, prompt, conversation_id, status, schedule_json,
                    next_run_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    automation_id,
                    title,
                    prompt,
                    _optional_identifier(conversation_id),
                    AutomationStatus.ACTIVE.value,
                    schedule.model_dump_json(),
                    next_run_at.astimezone(UTC).isoformat(),
                    now,
                    now,
                ),
            )
            await database.commit()
        automation = await self.require(automation_id)
        return automation

    async def get(self, automation_id: str) -> Automation | None:
        async with self._connect() as database:
            cursor = await database.execute(
                "SELECT * FROM automations WHERE id = ?",
                (_required_identifier(automation_id, "automation_id"),),
            )
            row = await cursor.fetchone()
        return _automation_from_row(row) if row is not None else None

    async def resolve(self, identifier: str) -> Automation | None:
        """按完整 ID 或唯一前缀查找。"""

        normalized = identifier.strip()
        if not normalized:
            return None
        exact = await self.get(normalized)
        if exact is not None:
            return exact
        async with self._connect() as database:
            cursor = await database.execute(
                """
                SELECT * FROM automations
                WHERE id LIKE ?
                ORDER BY updated_at DESC LIMIT 2
                """,
                (f"{normalized}%",),
            )
            rows = await cursor.fetchall()
        if len(rows) > 1:
            raise ValueError(f"Automation ID 前缀不唯一：{identifier}")
        return _automation_from_row(rows[0]) if rows else None

    async def list(
        self,
        *,
        status: AutomationStatus | str | None = None,
        conversation_id: str | None = None,
        limit: int = 50,
    ) -> tuple[Automation, ...]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        clauses: list[str] = []
        parameters: list[object] = []
        if status is not None:
            clauses.append("status = ?")
            parameters.append(AutomationStatus(status).value)
        if conversation_id is not None:
            clauses.append("conversation_id = ?")
            parameters.append(_required_identifier(conversation_id, "conversation_id"))
        query = "SELECT * FROM automations"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY updated_at DESC LIMIT ?"
        parameters.append(limit)

        async with self._connect() as database:
            cursor = await database.execute(query, tuple(parameters))
            rows = await cursor.fetchall()
        return tuple(_automation_from_row(row) for row in rows)

    async def list_active(self) -> tuple[Automation, ...]:
        """启动恢复需要全部 ACTIVE 记录，独立于展示列表的分页。"""

        async with self._connect() as database:
            cursor = await database.execute(
                """
                SELECT * FROM automations
                WHERE status = ?
                ORDER BY updated_at DESC
                """,
                (AutomationStatus.ACTIVE.value,),
            )
            rows = await cursor.fetchall()
        return tuple(_automation_from_row(row) for row in rows)

    async def list_for_conversation(
        self,
        conversation_id: str,
    ) -> tuple[Automation, ...]:
        """不截断地列出会话关联的全部自动化。"""

        normalized = _required_identifier(conversation_id, "conversation_id")
        async with self._connect() as database:
            cursor = await database.execute(
                """
                SELECT * FROM automations
                WHERE conversation_id = ?
                ORDER BY updated_at DESC
                """,
                (normalized,),
            )
            rows = await cursor.fetchall()
        return tuple(_automation_from_row(row) for row in rows)

    async def delete_for_conversation(self, conversation_id: str) -> int:
        """删除会话关联的全部自动化记录。"""

        normalized = _required_identifier(conversation_id, "conversation_id")
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            await database.execute(
                "DELETE FROM automation_claims WHERE automation_id IN "
                "(SELECT id FROM automations WHERE conversation_id = ?)",
                (normalized,),
            )
            cursor = await database.execute(
                "DELETE FROM automations WHERE conversation_id = ?",
                (normalized,),
            )
            await database.commit()
        return max(cursor.rowcount, 0)

    async def update_status(
        self,
        automation_id: str,
        status: AutomationStatus,
        *,
        next_run_at: datetime | None = None,
    ) -> Automation:
        """更新状态（可一并更新下一次触发时间）；非法转换被拒绝。"""

        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            current = await _require_row(database, automation_id)
            allowed = _AUTOMATION_TRANSITIONS[current.status]
            if status not in allowed:
                raise ValueError(
                    f"invalid automation transition: {current.status.value} -> "
                    f"{status.value}"
                )
            if status is AutomationStatus.PAUSED:
                # 即使马上恢复到同一时点，旧 dispatch 也不能用新认领创建 Run。
                await database.execute(
                    "UPDATE automation_claims SET claim_id = NULL "
                    "WHERE automation_id = ? AND entered = 0",
                    (automation_id,),
                )
            await database.execute(
                """
                UPDATE automations
                SET status = ?, next_run_at = COALESCE(?, next_run_at),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    status.value,
                    (
                        next_run_at.astimezone(UTC).isoformat()
                        if next_run_at is not None
                        else None
                    ),
                    _now(),
                    automation_id,
                ),
            )
            await _forget_consumed(database, automation_id)
            await database.commit()
        return await self.require(automation_id)

    async def complete_once(self, automation_id: str) -> None:
        """消费已启动的一次性计划，不覆盖运行期间的用户暂停或取消。"""

        async with self._connect() as database:
            await database.execute(
                """
                UPDATE automations
                SET status = 'completed', next_run_at = NULL, updated_at = ?
                WHERE id = ? AND status = 'active' AND last_run_id IS NOT NULL
                """,
                (_now(), automation_id),
            )
            await database.commit()

    async def set_next_run_at(
        self,
        automation_id: str,
        next_run_at: datetime,
    ) -> Automation:
        """仅推进仍处于 ACTIVE 的计划，保留已记录的 Run 信息。"""

        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            await database.execute(
                """
                UPDATE automations
                SET next_run_at = ?, updated_at = ?
                WHERE id = ? AND status = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM automation_claims c
                      WHERE c.automation_id = automations.id
                        AND c.scheduled_for = automations.next_run_at
                        AND c.run_id IS NOT NULL
                  )
                """,
                (
                    next_run_at.astimezone(UTC).isoformat(),
                    _now(),
                    automation_id,
                    AutomationStatus.ACTIVE.value,
                ),
            )
            await _forget_consumed(database, automation_id)
            await database.commit()
        return await self.require(automation_id)

    async def mark_triggered(
        self,
        automation_id: str,
        *,
        last_run_id: str,
        last_run_at: datetime,
        next_run_at: datetime | None = None,
    ) -> Automation:
        """记录一次触发：更新 last_run_id / last_run_at / next_run_at。"""

        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            await _require_row(database, automation_id)
            await database.execute(
                """
                UPDATE automations
                SET last_run_id = ?, last_run_at = ?,
                    next_run_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    _required_identifier(last_run_id, "last_run_id"),
                    last_run_at.astimezone(UTC).isoformat(),
                    (
                        next_run_at.astimezone(UTC).isoformat()
                        if next_run_at is not None
                        else None
                    ),
                    _now(),
                    automation_id,
                ),
            )
            await _forget_consumed(database, automation_id)
            await database.commit()
        return await self.require(automation_id)

    async def require(self, automation_id: str) -> Automation:
        automation = await self.get(automation_id)
        if automation is None:
            raise KeyError(f"Automation 不存在：{automation_id}")
        return automation

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        database = await aiosqlite.connect(self.database_path)
        database.row_factory = aiosqlite.Row
        try:
            yield database
        finally:
            await database.close()


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def _forget_consumed(database: aiosqlite.Connection, automation_id: str) -> None:
    await database.execute(
        """
        DELETE FROM automation_claims WHERE automation_id = ?
          AND NOT EXISTS (
              SELECT 1 FROM automations a WHERE a.id = automation_claims.automation_id
                AND a.next_run_at = automation_claims.scheduled_for
                AND a.status IN ('active', 'paused')
          )
        """,
        (automation_id,),
    )


def _required_identifier(value: str, field: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field} cannot be empty")
    return normalized


def _optional_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    return _required_identifier(value, "identifier")


async def _require_row(
    database: aiosqlite.Connection,
    automation_id: str,
) -> Automation:
    cursor = await database.execute(
        "SELECT * FROM automations WHERE id = ?",
        (_required_identifier(automation_id, "automation_id"),),
    )
    row = await cursor.fetchone()
    if row is None:
        raise KeyError(f"Automation 不存在：{automation_id}")
    return _automation_from_row(row)


def _automation_from_row(row: aiosqlite.Row) -> Automation:
    return Automation(
        id=row["id"],
        title=row["title"] or "",
        prompt=row["prompt"],
        conversation_id=row["conversation_id"],
        status=AutomationStatus(row["status"]),
        schedule=Schedule.model_validate_json(row["schedule_json"]),
        next_run_at=(
            _parse_datetime(row["next_run_at"])
            if row["next_run_at"] is not None
            else None
        ),
        last_run_at=(
            _parse_datetime(row["last_run_at"])
            if row["last_run_at"] is not None
            else None
        ),
        last_run_id=row["last_run_id"],
        created_at=_parse_datetime(row["created_at"]),
        updated_at=_parse_datetime(row["updated_at"]),
    )


def _parse_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value)


__all__ = ["SQLiteAutomationStore"]
