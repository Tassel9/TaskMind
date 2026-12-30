"""基于现有 TaskMind SQLite 文件的 Run 生命周期存储。

与 CheckpointStore / TraceStore 共用同一个数据库文件（默认
``backend/.taskmind/taskmind.db``），维护 ``runs`` 和调度器共享的在途认领。
写入通过事务串行化，非法状态转换被拒绝。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import aiosqlite

from app.conversation import DEFAULT_DATABASE_PATH
from app.models.types import AgentMode
from app.verification import VerificationReport

from . import occurrences
from .models import (
    _ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    Run,
    RunStatus,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    conversation_id TEXT,
    status TEXT NOT NULL,
    user_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    error TEXT,
    stop_reason TEXT,
    verification_json TEXT,
    recovered_from_run_id TEXT,
    source TEXT,
    source_id TEXT,
    scheduled_for TEXT,
    triggered_at TEXT,
    mode TEXT NOT NULL DEFAULT 'normal'
);

CREATE INDEX IF NOT EXISTS idx_runs_conversation_updated
ON runs(conversation_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_runs_status_updated
ON runs(status, created_at DESC);
"""

# 旧库迁移：为已存在的 runs 表补齐 provenance 列（新库由 _SCHEMA 直接创建）。
_PROVENANCE_COLUMNS = (
    "verification_json TEXT",
    "recovered_from_run_id TEXT",
    "source TEXT",
    "source_id TEXT",
    "scheduled_for TEXT",
    "triggered_at TEXT",
    "mode TEXT NOT NULL DEFAULT 'normal'",
)


class SQLiteRunStore:
    """持久化 Run 生命周期记录，并强制状态转换合法性。"""

    def __init__(self, database_path: str | Path = DEFAULT_DATABASE_PATH) -> None:
        self.database_path = Path(database_path).expanduser().resolve()

    async def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as database:
            await database.executescript(_SCHEMA)
            await database.executescript(occurrences.SCHEMA)
            await database.execute("BEGIN IMMEDIATE")
            cursor = await database.execute("PRAGMA table_info(runs)")
            columns = {row["name"] for row in await cursor.fetchall()}
            for column in _PROVENANCE_COLUMNS:
                if column.split()[0] not in columns:
                    await database.execute(
                        f"ALTER TABLE runs ADD COLUMN {column}"
                    )
            # 旧库可能保留多个历史恢复记录，索引只用于加速查找。
            await database.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_recovery "
                "ON runs(recovered_from_run_id, status) "
                "WHERE recovered_from_run_id IS NOT NULL"
            )
            # 旧版可能重复触发过同一时点，保留所有历史记录。
            await database.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_automation_slot "
                "ON runs(source_id, scheduled_for) WHERE source = 'automation'"
            )
            await database.commit()

    async def create(
        self,
        *,
        conversation_id: str | None = None,
        user_message: str = "",
        recovered_from_run_id: str | None = None,
        source: str | None = None,
        source_id: str | None = None,
        scheduled_for: datetime | None = None,
        triggered_at: datetime | None = None,
        mode: AgentMode = AgentMode.NORMAL,
    ) -> Run:
        """创建一个 PENDING Run，并返回完整记录。"""

        run_id = uuid4().hex
        now = _now()
        conversation_id = _optional_identifier(conversation_id)
        source_id = _optional_identifier(source_id)
        due = scheduled_for.astimezone(UTC).isoformat() if scheduled_for else None
        recovered_from_run_id = _optional_identifier(recovered_from_run_id)
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            if source == "automation" and source_id and due:
                reserved = await occurrences.reserved_run(database, source_id, due)
                if reserved:
                    prior = await _require_row(database, reserved)
                    if (
                        prior.conversation_id != conversation_id
                        or prior.user_message != user_message
                    ):
                        raise ValueError("automation input changed after reservation")
                    return prior
                # 认领与 Run 的关联同 INSERT 一起提交，不依赖启动后的回调。
                await database.execute(
                    "UPDATE automation_claims SET run_id = ? "
                    "WHERE automation_id = ? AND scheduled_for = ?",
                    (run_id, source_id, due),
                )
            if recovered_from_run_id is not None:
                # 与 INSERT 共用写事务，两个独立连接也只能创建一个有效后继。
                await _check_recovery_source(
                    database, recovered_from_run_id, conversation_id
                )
            await database.execute(
                """
                INSERT INTO runs (
                    run_id, conversation_id, status, user_message,
                    created_at, updated_at, recovered_from_run_id,
                    source, source_id, scheduled_for, triggered_at, mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    conversation_id,
                    RunStatus.PENDING.value,
                    user_message,
                    now,
                    now,
                    recovered_from_run_id,
                    source,
                    source_id,
                    due,
                    (
                        triggered_at.astimezone(UTC).isoformat()
                        if triggered_at is not None
                        else None
                    ),
                    AgentMode(mode).value,
                ),
            )
            await database.commit()
        run = await self.require(run_id)
        return run

    async def get(self, run_id: str) -> Run | None:
        async with self._connect() as database:
            cursor = await database.execute(
                "SELECT * FROM runs WHERE run_id = ?",
                (_required_identifier(run_id, "run_id"),),
            )
            row = await cursor.fetchone()
        return _run_from_row(row) if row is not None else None

    async def list_runs(
        self,
        *,
        conversation_id: str | None = None,
        status: RunStatus | str | None = None,
        limit: int = 20,
    ) -> tuple[Run, ...]:
        """按创建时间倒序列出 Run；支持按会话 / 状态简单过滤。"""

        if limit < 1:
            raise ValueError("limit must be at least 1")
        clauses: list[str] = []
        parameters: list[object] = []
        if conversation_id is not None:
            clauses.append("conversation_id = ?")
            parameters.append(_required_identifier(conversation_id, "conversation_id"))
        if status is not None:
            clauses.append("status = ?")
            parameters.append(RunStatus(status).value)
        query = "SELECT * FROM runs"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at DESC LIMIT ?"
        parameters.append(limit)

        async with self._connect() as database:
            cursor = await database.execute(query, tuple(parameters))
            rows = await cursor.fetchall()
        return tuple(_run_from_row(row) for row in rows)

    async def list_for_conversation(
        self,
        conversation_id: str,
        *,
        active_only: bool = False,
    ) -> tuple[Run, ...]:
        """不截断地列出会话 Run，供生命周期清理使用。"""

        normalized = _required_identifier(conversation_id, "conversation_id")
        query = "SELECT * FROM runs WHERE conversation_id = ?"
        parameters: list[object] = [normalized]
        if active_only:
            query += " AND status IN (?, ?)"
            parameters.extend(
                (RunStatus.PENDING.value, RunStatus.RUNNING.value)
            )
        query += " ORDER BY created_at DESC"
        async with self._connect() as database:
            cursor = await database.execute(query, tuple(parameters))
            rows = await cursor.fetchall()
        return tuple(_run_from_row(row) for row in rows)

    async def active_run_ids(self) -> set[str]:
        """审批清理用完整集合，与界面分页无关。"""

        async with self._connect() as database:
            rows = await database.execute_fetchall(
                "SELECT run_id FROM runs WHERE status IN ('pending', 'running')"
            )
        return {row["run_id"] for row in rows}

    async def enter_automation(self, run_id: str, claim_id: str) -> None:
        """在任务已登记、实际调用 Runtime 之前提交执行边界。"""

        async with self._connect() as database:
            cursor = await database.execute(
                """
                UPDATE automation_claims SET entered = 1
                WHERE run_id = ? AND claim_id = ? AND entered = 0
                  AND EXISTS (
                      SELECT 1 FROM automations a
                      WHERE a.id = automation_claims.automation_id
                        AND a.next_run_at = automation_claims.scheduled_for
                        AND a.status = 'active'
                  )
                  AND EXISTS (
                      SELECT 1 FROM runs r WHERE r.run_id = automation_claims.run_id
                        AND r.status = 'running'
                  )
                """,
                (run_id, claim_id),
            )
            if cursor.rowcount != 1:
                raise occurrences.OccurrenceRevoked("automation no longer active")
            await database.commit()

    async def requeue_unentered(self, run_id: str | None = None) -> None:
        """仅回退持有未进入执行标记的在途 Run。旧数据和未知结果不重放。"""

        async with self._connect() as database:
            await database.execute(
                """
                UPDATE runs SET status = 'pending', started_at = NULL, updated_at = ?
                WHERE status = 'running' AND source = 'automation'
                  AND (? IS NULL OR run_id = ?)
                  AND EXISTS (
                      SELECT 1 FROM automation_claims c WHERE c.run_id = runs.run_id
                        AND c.entered = 0 AND c.automation_id = runs.source_id
                        AND c.scheduled_for = runs.scheduled_for
                  )
                """,
                (_now(), run_id, run_id),
            )
            await database.commit()

    async def iter_for_recovery(self) -> AsyncIterator[Run]:
        """按不可变的 run_id 翻页，逐条写回状态后不会跳过下一页。"""

        cursor = ""
        while True:
            async with self._connect() as database:
                rows = await database.execute_fetchall(
                    """
                    SELECT * FROM runs
                    WHERE status IN ('pending', 'running') AND run_id > ?
                      AND NOT (status = 'pending' AND EXISTS (
                          SELECT 1 FROM automation_claims AS c
                          WHERE c.run_id = runs.run_id
                      ))
                    ORDER BY run_id LIMIT 64
                    """,
                    (cursor,),
                )
            if not rows:
                return
            for row in rows:
                yield _run_from_row(row)
            cursor = rows[-1]["run_id"]

    async def delete_for_conversation(self, conversation_id: str) -> int:
        """删除某会话的全部 Run 生命周期记录。"""

        normalized = _required_identifier(conversation_id, "conversation_id")
        async with self._connect() as database:
            cursor = await database.execute(
                "DELETE FROM runs WHERE conversation_id = ?",
                (normalized,),
            )
            await database.commit()
        return max(cursor.rowcount, 0)

    async def update_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        error: str | None = None,
        stop_reason: str | None = None,
        verification: VerificationReport | None = None,
    ) -> Run:
        """原子状态转换；非法转换抛 ValueError，终态不可再转换。"""

        if not isinstance(status, RunStatus):
            status = RunStatus(status)
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            current = await _require_row(database, run_id)
            allowed = _ALLOWED_TRANSITIONS[current.status]
            if status not in allowed:
                raise ValueError(
                    f"invalid run transition: {current.status.value} -> "
                    f"{status.value}"
                )
            now = _now()
            started_at = (
                current.started_at
                if current.started_at is not None
                else (now if status is RunStatus.RUNNING else None)
            )
            completed_at = (
                now
                if status in TERMINAL_STATUSES
                else None
            )
            await database.execute(
                """
                UPDATE runs
                SET status = ?, started_at = COALESCE(?, started_at),
                    updated_at = ?, completed_at = ?, error = ?, stop_reason = ?,
                    verification_json = ?
                WHERE run_id = ?
                """,
                (
                    status.value,
                    started_at,
                    now,
                    completed_at,
                    error,
                    stop_reason,
                    verification.model_dump_json() if verification else None,
                    run_id,
                ),
            )
            await database.commit()
        return await self.require(run_id)

    async def mark_started(self, run_id: str) -> Run:
        """RUNNING（仅允许 PENDING → RUNNING）。"""

        return await self.update_status(run_id, RunStatus.RUNNING)

    async def mark_completed(
        self,
        run_id: str,
        *,
        stop_reason: str | None = None,
        verification: VerificationReport | None = None,
    ) -> Run:
        return await self.update_status(
            run_id,
            RunStatus.COMPLETED,
            stop_reason=stop_reason,
            verification=verification,
        )

    async def mark_failed(
        self,
        run_id: str,
        *,
        error: str | None = None,
        stop_reason: str | None = None,
        verification: VerificationReport | None = None,
    ) -> Run:
        return await self.update_status(
            run_id,
            RunStatus.FAILED,
            error=error,
            stop_reason=stop_reason,
            verification=verification,
        )

    async def mark_cancelled(
        self,
        run_id: str,
        *,
        error: str | None = None,
    ) -> Run:
        return await self.update_status(
            run_id,
            RunStatus.CANCELLED,
            error=error,
        )

    async def mark_interrupted(
        self,
        run_id: str,
        *,
        error: str | None = None,
    ) -> Run:
        return await self.update_status(
            run_id,
            RunStatus.INTERRUPTED,
            error=error,
        )

    async def require(self, run_id: str) -> Run:
        run = await self.get(run_id)
        if run is None:
            raise KeyError(f"Run 不存在：{run_id}")
        return run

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


def _required_identifier(value: str, field: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field} cannot be empty")
    return normalized


def _optional_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    return _required_identifier(value, "identifier")


async def _require_row(database: aiosqlite.Connection, run_id: str) -> Run:
    cursor = await database.execute(
        "SELECT * FROM runs WHERE run_id = ?",
        (_required_identifier(run_id, "run_id"),),
    )
    row = await cursor.fetchone()
    if row is None:
        raise KeyError(f"Run 不存在：{run_id}")
    return _run_from_row(row)


async def _check_recovery_source(
    database: aiosqlite.Connection,
    run_id: str,
    conversation_id: str | None,
) -> None:
    """失败或取消后可显式再试；再次中断时应从后继的检查点继续。"""

    parent = await _require_row(database, run_id)
    if parent.status is not RunStatus.INTERRUPTED:
        raise ValueError(f"only interrupted run can be recovered: {run_id}")
    if parent.conversation_id != conversation_id:
        raise ValueError("recovery conversation does not match original run")
    cursor = await database.execute(
        """
        SELECT run_id, status FROM runs
        WHERE recovered_from_run_id = ? AND status NOT IN (?, ?)
        ORDER BY created_at DESC LIMIT 1
        """,
        (run_id, RunStatus.FAILED.value, RunStatus.CANCELLED.value),
    )
    child = await cursor.fetchone()
    if child is not None:
        raise ValueError(
            f"run {run_id} already has a recovery run: "
            f"{child['run_id']} ({child['status']})"
        )


def _run_from_row(row: aiosqlite.Row) -> Run:
    return Run(
        id=row["run_id"],
        conversation_id=row["conversation_id"],
        status=RunStatus(row["status"]),
        user_message=row["user_message"] or "",
        created_at=_parse_datetime(row["created_at"]),
        started_at=(
            _parse_datetime(row["started_at"])
            if row["started_at"] is not None
            else None
        ),
        updated_at=_parse_datetime(row["updated_at"]),
        completed_at=(
            _parse_datetime(row["completed_at"])
            if row["completed_at"] is not None
            else None
        ),
        error=row["error"],
        stop_reason=row["stop_reason"],
        verification=(
            VerificationReport.model_validate_json(row["verification_json"])
            if row["verification_json"] else None
        ),
        recovered_from_run_id=row["recovered_from_run_id"],
        source=row["source"] if "source" in row.keys() else None,
        source_id=(
            row["source_id"] if "source_id" in row.keys() else None
        ),
        scheduled_for=(
            _parse_datetime(row["scheduled_for"])
            if "scheduled_for" in row.keys()
            and row["scheduled_for"] is not None
            else None
        ),
        triggered_at=(
            _parse_datetime(row["triggered_at"])
            if "triggered_at" in row.keys()
            and row["triggered_at"] is not None
            else None
        ),
        mode=(
            AgentMode(row["mode"])
            if "mode" in row.keys() and row["mode"] is not None
            else AgentMode.NORMAL
        ),
    )


def _parse_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value)


__all__ = ["SQLiteRunStore"]
