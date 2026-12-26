"""基于现有 TaskMind SQLite 文件的 Run Checkpoint 存储。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from app.agent.result import AgentStopReason
from app.conversation import DEFAULT_DATABASE_PATH
from app.models.types import Message, MessageRole, ToolCall, ToolResult
from app.verification import FrozenDelivery

from .model_requests import MODEL_REQUEST_SCHEMA, ModelRequestStore
from .models import CheckpointPhase, CheckpointStatus, RunCheckpoint
from .operations import OPERATION_SCHEMA, ToolOperation, bind_scope, claim_dispatch

_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_checkpoints (
    run_id TEXT PRIMARY KEY,
    conversation_id TEXT,
    user_message_json TEXT NOT NULL,
    delivery_json TEXT,
    status TEXT NOT NULL,
    phase TEXT NOT NULL,
    step INTEGER NOT NULL DEFAULT 0,
    pending_tool_calls_json TEXT NOT NULL DEFAULT '[]',
    completed_tool_results_json TEXT NOT NULL DEFAULT '[]',
    stop_reason TEXT,
    error TEXT,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    recovered_by_run_id TEXT,
    revision INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_run_checkpoints_conversation_updated
ON run_checkpoints(conversation_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_run_checkpoints_status
ON run_checkpoints(status, updated_at DESC);
"""


class SQLiteCheckpointStore:
    """持久化 Run 的最后确认边界，并提供中断恢复查询。"""

    def __init__(self, database_path: str | Path = DEFAULT_DATABASE_PATH) -> None:
        self.database_path = Path(database_path).expanduser().resolve()
        self.model_requests = ModelRequestStore(self._connect)

    async def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as database:
            await database.executescript(
                _SCHEMA + OPERATION_SCHEMA + MODEL_REQUEST_SCHEMA
            )
            await database.execute("BEGIN IMMEDIATE")
            cursor = await database.execute("PRAGMA table_info(run_checkpoints)")
            if "delivery_json" not in {row["name"] for row in await cursor.fetchall()}:
                await database.execute(
                    "ALTER TABLE run_checkpoints ADD COLUMN delivery_json TEXT"
                )
            await database.commit()

    async def start(
        self,
        run_id: str,
        *,
        conversation_id: str | None,
        user_message: Message,
        recovery_run_id: str | None = None,
        delivery: FrozenDelivery | None = None,
    ) -> RunCheckpoint:
        """创建 running Checkpoint；重复 run_id 会被拒绝。"""

        if user_message.role is not MessageRole.USER:
            raise ValueError("checkpoint user_message must have user role")
        now = datetime.now(UTC).isoformat()
        run_id = _required_identifier(run_id, "run_id")
        conversation_id = _optional_identifier(conversation_id)
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            if recovery_run_id is not None:
                parent = await _require_row(database, recovery_run_id)
                if (
                    parent.status is not CheckpointStatus.INTERRUPTED
                    or parent.recovered_by_run_id is not None
                    or parent.conversation_id != conversation_id
                ):
                    raise ValueError("invalid recovery checkpoint")
                recovery_run_id = parent.run_id
                delivery = parent.delivery or delivery
            try:
                await database.execute(
                    """
                    INSERT INTO run_checkpoints (
                        run_id, conversation_id, user_message_json, status, phase,
                        started_at, updated_at, delivery_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        conversation_id,
                        user_message.model_dump_json(),
                        CheckpointStatus.RUNNING.value,
                        CheckpointPhase.STARTING.value,
                        now,
                        now,
                        delivery.model_dump_json() if delivery else None,
                    ),
                )
            except aiosqlite.IntegrityError as exc:
                raise ValueError(f"Checkpoint 已存在：{run_id}") from exc
            await bind_scope(database, run_id, recovery_run_id)
            await database.commit()
        return await self._require(run_id)

    async def chain_run_ids(self, run_id: str) -> tuple[str, ...]:
        """恢复链的所有尝试，包含失败和取消的分支，原请求在首位。"""
        async with self._connect() as database:
            cursor = await database.execute(
                """SELECT run_id FROM run_operation_scopes
                   WHERE root_run_id = (SELECT root_run_id FROM run_operation_scopes
                                        WHERE run_id = ?) ORDER BY rowid""",
                (run_id,),
            )
            return tuple(row["run_id"] for row in await cursor.fetchall())

    async def operations(self, run_id: str) -> tuple[ToolOperation, ...]:
        """未派发的批内调用没有记录。已派发但没有回执的记录保持 unknown。"""
        async with self._connect() as database:
            cursor = await database.execute(
                """SELECT * FROM tool_operations WHERE root_run_id =
                   (SELECT root_run_id FROM run_operation_scopes WHERE run_id = ?)
                   ORDER BY action_index""",
                (run_id,),
            )
            return tuple(ToolOperation.from_row(row) for row in await cursor.fetchall())

    async def has_unresolved_operations(self, run_id: str) -> bool:
        """旧库没有逐项派发记录，恢复时还须沿原始链核对未决批次。"""
        async with self._connect() as database:
            cursor = await database.execute(
                """SELECT s.root_run_id, s.legacy, EXISTS (
                       SELECT 1 FROM tool_operations o
                       WHERE o.root_run_id = s.root_run_id AND o.state = 'unknown'
                   ) AS unresolved
                   FROM run_operation_scopes s WHERE s.run_id = ?""",
                (run_id,),
            )
            scope = await cursor.fetchone()
            if scope is None or scope["unresolved"]:
                return True
            if not scope["legacy"]:
                return False

            # 旧库可能在升级前已恢复多次。新链的根是升级时的最后一次中断，
            # 其祖先仍可能留有未决操作。独立使用 CheckpointStore 时没有 runs。
            cursor = await database.execute("PRAGMA table_info(runs)")
            columns = {row["name"] for row in await cursor.fetchall()}
            if "recovered_from_run_id" in columns:
                cursor = await database.execute(
                    """WITH RECURSIVE ancestors(run_id) AS (
                           SELECT ?
                           UNION
                           SELECT r.recovered_from_run_id FROM runs r
                           JOIN ancestors a ON a.run_id = r.run_id
                           WHERE r.recovered_from_run_id IS NOT NULL
                       )
                       SELECT c.pending_tool_calls_json FROM run_checkpoints c
                       JOIN ancestors a ON a.run_id = c.run_id""",
                    (scope["root_run_id"],),
                )
            else:
                cursor = await database.execute(
                    """SELECT pending_tool_calls_json FROM run_checkpoints
                       WHERE run_id = ?""",
                    (scope["root_run_id"],),
                )
            return any(
                json.loads(row["pending_tool_calls_json"])
                for row in await cursor.fetchall()
            )

    async def claim_operation(self, **identity: Any) -> tuple[ToolOperation, bool]:
        """事务提交后才允许调用方启动工具。"""
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            claim = await claim_dispatch(database, **identity)
            await database.commit()
            return claim

    async def stage_import(
        self, operation_id: str, workspace: str, path: str, digest: str, version: str
    ) -> None:
        """Bind the import receipt before linking the file."""
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE tool_operations SET workspace = ?, relative_path = ?,
                   target_digest = ?, target_version = ?
                   WHERE operation_id = ? AND state = 'unknown'
                     AND tool_name = 'run_shell_command' AND target_version IS NULL
                     AND run_id IN (SELECT run_id FROM run_checkpoints
                                    WHERE status = 'running')""",
                (workspace, path, digest, version, operation_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("import operation is no longer active")
            await db.commit()

    async def stage_write(self, operation_id: str, version: str) -> None:
        """在同目录原子替换之前保存临时文件的标识，供强退后只读核实。"""
        async with self._connect() as database:
            cursor = await database.execute(
                """UPDATE tool_operations SET target_version = ?
                   WHERE operation_id = ? AND target_version IS NULL
                     AND state = 'unknown' AND tool_name = 'write_file'
                     AND run_id IN (SELECT run_id FROM run_checkpoints
                                    WHERE status = 'running')""",
                (version, operation_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("write operation is no longer active")
            await database.commit()

    async def resolve_operation(
        self, operation_id: str, result: ToolResult
    ) -> None:
        """只有成功凭证或工具明确确认未提交时才能脱离 unknown。"""
        async with self._connect() as database:
            await database.execute(
                """UPDATE tool_operations SET state = ?, result_json = ?,
                          resolved_at = ?
                   WHERE operation_id = ? AND state = 'unknown'""",
                (
                    "confirmed" if result.success else "no_effect",
                    result.model_dump_json(), datetime.now(UTC).isoformat(),
                    operation_id,
                ),
            )
            await database.commit()

    async def before_model(self, run_id: str, *, step: int) -> RunCheckpoint:
        """在发起模型请求前保存边界。"""

        return await self._update_running(
            run_id,
            phase=CheckpointPhase.MODEL_REQUEST,
            step=step,
            pending_tool_calls=(),
        )

    async def before_tools(
        self,
        run_id: str,
        *,
        step: int,
        tool_calls: Sequence[ToolCall],
    ) -> RunCheckpoint:
        """工具执行前先持久化全部待执行调用。"""

        if not tool_calls:
            raise ValueError("before_tools requires at least one tool call")
        return await self._update_running(
            run_id,
            phase=CheckpointPhase.TOOL_EXECUTION,
            step=step,
            pending_tool_calls=tuple(tool_calls),
        )

    async def complete_tool(
        self,
        run_id: str,
        result: ToolResult,
    ) -> RunCheckpoint:
        """记录一个工具的统一结果，并从待执行集合移除。"""

        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            checkpoint = await _require_row(database, run_id)
            _require_running(checkpoint)
            pending = list(checkpoint.pending_tool_calls)
            matching = [
                call for call in pending if call.id == result.tool_call_id
            ]
            if len(matching) != 1:
                raise ValueError(
                    f"工具调用不在 Checkpoint 待执行集合中：{result.tool_call_id}"
                )
            pending = [call for call in pending if call.id != result.tool_call_id]
            completed = (*checkpoint.completed_tool_results, result)
            phase = (
                CheckpointPhase.TOOL_EXECUTION
                if pending
                else CheckpointPhase.TOOL_RESULTS_READY
            )
            await _write_progress(
                database,
                checkpoint,
                phase=phase,
                step=checkpoint.step,
                pending_tool_calls=pending,
                completed_tool_results=completed,
            )
            await database.commit()
        return await self._require(run_id)

    async def complete(
        self,
        run_id: str,
        *,
        stop_reason: AgentStopReason,
    ) -> RunCheckpoint:
        return await self._finish(
            run_id,
            status=CheckpointStatus.COMPLETED,
            stop_reason=stop_reason,
        )

    async def fail(
        self,
        run_id: str,
        *,
        stop_reason: AgentStopReason,
        error: str | None,
    ) -> RunCheckpoint:
        return await self._finish(
            run_id,
            status=CheckpointStatus.FAILED,
            stop_reason=stop_reason,
            error=error,
        )

    async def interrupt(
        self,
        run_id: str,
        *,
        error: str | None = None,
    ) -> RunCheckpoint:
        """保留当前 phase 与未决工具，仅把 running 标记为 interrupted。"""

        return await self._finish(
            run_id,
            status=CheckpointStatus.INTERRUPTED,
            error=error,
            preserve_phase=True,
        )

    async def preserve_early_recovery(
        self, run_id: str, *, source_run_id: str
    ) -> None:
        """恢复刚启动就被暂停时，保留上次边界并注明证据来自哪次执行。

        调用方已经等到本地执行退出。只有尚无自身工具调用的后继可以继承，
        防止把新结果或另一次恢复的标记覆盖掉。
        """

        now = datetime.now(UTC).isoformat()
        async with self._connect() as database:
            cursor = await database.execute(
                """
                INSERT INTO run_checkpoints (
                    run_id, conversation_id, user_message_json, status, phase,
                    step, pending_tool_calls_json, completed_tool_results_json,
                    error, started_at, updated_at, completed_at, delivery_json
                )
                SELECT ?, conversation_id, user_message_json, 'interrupted',
                       phase, step, pending_tool_calls_json,
                       completed_tool_results_json,
                       ?, ?, ?, ?, delivery_json
                FROM run_checkpoints
                WHERE run_id = ? AND status = 'interrupted'
                  AND recovered_by_run_id IS NULL
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status, phase = excluded.phase,
                    step = excluded.step,
                    pending_tool_calls_json = excluded.pending_tool_calls_json,
                    completed_tool_results_json = excluded.completed_tool_results_json,
                    delivery_json = excluded.delivery_json,
                    error = excluded.error, updated_at = excluded.updated_at,
                    completed_at = excluded.completed_at, revision = revision + 1
                WHERE status IN ('running', 'interrupted')
                  AND recovered_by_run_id IS NULL
                  AND pending_tool_calls_json = '[]'
                  AND completed_tool_results_json = '[]'
                """,
                (
                    run_id,
                    f"Paused before tools. Inherited checkpoint from {source_run_id}",
                    now,
                    now,
                    now,
                    source_run_id,
                ),
            )
            if cursor.rowcount:
                await bind_scope(database, run_id, source_run_id)
            await database.commit()

    async def recover_running(
        self,
        *,
        conversation_id: str | None = None,
    ) -> tuple[RunCheckpoint, ...]:
        """启动时把遗留 running 转成 interrupted，并返回恢复记录。"""

        query = "SELECT run_id FROM run_checkpoints WHERE status = ?"
        parameters: list[object] = [CheckpointStatus.RUNNING.value]
        if conversation_id is not None:
            query += " AND conversation_id = ?"
            parameters.append(_required_identifier(conversation_id, "conversation_id"))
        async with self._connect() as database:
            cursor = await database.execute(query, tuple(parameters))
            run_ids = [row["run_id"] for row in await cursor.fetchall()]
        recovered: list[RunCheckpoint] = []
        for run_id in run_ids:
            recovered.append(
                await self.interrupt(
                    run_id,
                    error="process ended before Run reached a terminal state",
                )
            )
        return tuple(recovered)

    async def latest_unrecovered(
        self,
        conversation_id: str,
    ) -> RunCheckpoint | None:
        """返回当前会话最近一条尚未核对的中断记录。"""

        async with self._connect() as database:
            cursor = await database.execute(
                """
                SELECT * FROM run_checkpoints
                WHERE conversation_id = ?
                  AND status = ?
                  AND recovered_by_run_id IS NULL
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (
                    _required_identifier(conversation_id, "conversation_id"),
                    CheckpointStatus.INTERRUPTED.value,
                ),
            )
            row = await cursor.fetchone()
        return _checkpoint_from_row(row) if row is not None else None

    async def get_unrecovered(self, run_id: str) -> RunCheckpoint | None:
        """返回指定 Run 的未核对中断记录（仅 INTERRUPTED 且未 recovered）。

        供 RunManager.recover() 精确定位要恢复的 Checkpoint，而不是按会话
        取最近一条（避免会话内存在多个中断 Run 时恢复错对象）。
        """

        async with self._connect() as database:
            cursor = await database.execute(
                """
                SELECT * FROM run_checkpoints
                WHERE run_id = ?
                  AND status = ?
                  AND recovered_by_run_id IS NULL
                LIMIT 1
                """,
                (
                    _required_identifier(run_id, "run_id"),
                    CheckpointStatus.INTERRUPTED.value,
                ),
            )
            row = await cursor.fetchone()
        return _checkpoint_from_row(row) if row is not None else None

    async def mark_recovered(
        self,
        interrupted_run_id: str,
        *,
        recovered_by_run_id: str,
    ) -> RunCheckpoint:
        """首个恢复者写入关联；重复确认同一 Run 保持版本号和时间不变。"""

        target = _required_identifier(recovered_by_run_id, "recovered_by_run_id")
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            checkpoint = await _require_row(database, interrupted_run_id)
            if checkpoint.status is not CheckpointStatus.INTERRUPTED:
                raise ValueError("only interrupted checkpoint can be recovered")
            if checkpoint.recovered_by_run_id == target:
                return checkpoint
            if checkpoint.recovered_by_run_id is not None:
                raise ValueError(
                    f"checkpoint already recovered by {checkpoint.recovered_by_run_id}"
                )
            await database.execute(
                """
                UPDATE run_checkpoints
                SET recovered_by_run_id = ?, updated_at = ?, revision = revision + 1
                WHERE run_id = ?
                """,
                (
                    target,
                    datetime.now(UTC).isoformat(),
                    checkpoint.run_id,
                ),
            )
            await database.commit()
        return await self._require(interrupted_run_id)

    async def get(self, run_id: str) -> RunCheckpoint | None:
        async with self._connect() as database:
            cursor = await database.execute(
                "SELECT * FROM run_checkpoints WHERE run_id = ?",
                (_required_identifier(run_id, "run_id"),),
            )
            row = await cursor.fetchone()
        return _checkpoint_from_row(row) if row is not None else None

    async def list(
        self,
        *,
        conversation_id: str | None = None,
        limit: int = 20,
    ) -> tuple[RunCheckpoint, ...]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        query = "SELECT * FROM run_checkpoints"
        parameters: list[object] = []
        if conversation_id is not None:
            query += " WHERE conversation_id = ?"
            parameters.append(_required_identifier(conversation_id, "conversation_id"))
        query += " ORDER BY updated_at DESC LIMIT ?"
        parameters.append(limit)
        async with self._connect() as database:
            cursor = await database.execute(query, tuple(parameters))
            rows = await cursor.fetchall()
        return tuple(_checkpoint_from_row(row) for row in rows)

    async def delete_for_conversation(
        self,
        conversation_id: str,
        *,
        run_ids: tuple[str, ...] = (),
    ) -> int:
        """删除会话直接或经 Run 关联的全部恢复点。"""

        normalized = _required_identifier(conversation_id, "conversation_id")
        query = "DELETE FROM run_checkpoints WHERE conversation_id = ?"
        parameters: list[object] = [normalized]
        if run_ids:
            placeholders = ",".join("?" for _ in run_ids)
            query += f" OR run_id IN ({placeholders})"
            parameters.extend(run_ids)
        async with self._connect() as database:
            cursor = await database.execute(query, tuple(parameters))
            await database.commit()
        return max(cursor.rowcount, 0)

    async def _update_running(
        self,
        run_id: str,
        *,
        phase: CheckpointPhase,
        step: int,
        pending_tool_calls: Sequence[ToolCall],
    ) -> RunCheckpoint:
        if step < 1:
            raise ValueError("checkpoint step must be at least 1")
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            checkpoint = await _require_row(database, run_id)
            _require_running(checkpoint)
            if checkpoint.pending_tool_calls:
                raise ValueError(
                    "cannot advance checkpoint while tool calls are pending"
                )
            await _write_progress(
                database,
                checkpoint,
                phase=phase,
                step=step,
                pending_tool_calls=pending_tool_calls,
                completed_tool_results=checkpoint.completed_tool_results,
            )
            await database.commit()
        return await self._require(run_id)

    async def _finish(
        self,
        run_id: str,
        *,
        status: CheckpointStatus,
        stop_reason: AgentStopReason | None = None,
        error: str | None = None,
        preserve_phase: bool = False,
    ) -> RunCheckpoint:
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            checkpoint = await _require_row(database, run_id)
            _require_running(checkpoint)
            if (
                status is CheckpointStatus.COMPLETED
                and checkpoint.pending_tool_calls
            ):
                raise ValueError(
                    "completed checkpoint cannot contain pending tool calls"
                )
            now = datetime.now(UTC).isoformat()
            await database.execute(
                """
                UPDATE run_checkpoints
                SET status = ?, phase = ?, stop_reason = ?, error = ?,
                    updated_at = ?, completed_at = ?, revision = revision + 1
                WHERE run_id = ?
                """,
                (
                    status.value,
                    (
                        checkpoint.phase.value
                        if preserve_phase
                        else CheckpointPhase.FINISHED.value
                    ),
                    stop_reason.value if stop_reason else None,
                    error,
                    now,
                    now,
                    run_id,
                ),
            )
            await database.commit()
        return await self._require(run_id)

    async def _require(self, run_id: str) -> RunCheckpoint:
        checkpoint = await self.get(run_id)
        if checkpoint is None:
            raise KeyError(f"Checkpoint 不存在：{run_id}")
        return checkpoint

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        database = await aiosqlite.connect(self.database_path)
        database.row_factory = aiosqlite.Row
        try:
            yield database
        finally:
            await database.close()


async def _require_row(
    database: aiosqlite.Connection,
    run_id: str,
) -> RunCheckpoint:
    cursor = await database.execute(
        "SELECT * FROM run_checkpoints WHERE run_id = ?",
        (_required_identifier(run_id, "run_id"),),
    )
    row = await cursor.fetchone()
    if row is None:
        raise KeyError(f"Checkpoint 不存在：{run_id}")
    return _checkpoint_from_row(row)


async def _write_progress(
    database: aiosqlite.Connection,
    checkpoint: RunCheckpoint,
    *,
    phase: CheckpointPhase,
    step: int,
    pending_tool_calls: Sequence[ToolCall],
    completed_tool_results: Sequence[ToolResult],
) -> None:
    await database.execute(
        """
        UPDATE run_checkpoints
        SET phase = ?, step = ?, pending_tool_calls_json = ?,
            completed_tool_results_json = ?, updated_at = ?,
            revision = revision + 1
        WHERE run_id = ?
        """,
        (
            phase.value,
            step,
            _dump_models(pending_tool_calls),
            _dump_models(completed_tool_results),
            datetime.now(UTC).isoformat(),
            checkpoint.run_id,
        ),
    )


def _require_running(checkpoint: RunCheckpoint) -> None:
    if checkpoint.status is not CheckpointStatus.RUNNING:
        raise ValueError(
            f"Checkpoint 已结束，不能继续更新：{checkpoint.run_id}"
        )


def _checkpoint_from_row(row: aiosqlite.Row) -> RunCheckpoint:
    return RunCheckpoint(
        run_id=row["run_id"],
        conversation_id=row["conversation_id"],
        user_message=Message.model_validate_json(row["user_message_json"]),
        delivery=(
            FrozenDelivery.model_validate_json(row["delivery_json"])
            if row["delivery_json"] else None
        ),
        status=row["status"],
        phase=row["phase"],
        step=row["step"],
        pending_tool_calls=tuple(
            ToolCall.model_validate(item)
            for item in json.loads(row["pending_tool_calls_json"])
        ),
        completed_tool_results=tuple(
            ToolResult.model_validate(item)
            for item in json.loads(row["completed_tool_results_json"])
        ),
        stop_reason=row["stop_reason"],
        error=row["error"],
        started_at=datetime.fromisoformat(row["started_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
        completed_at=(
            datetime.fromisoformat(row["completed_at"])
            if row["completed_at"]
            else None
        ),
        recovered_by_run_id=row["recovered_by_run_id"],
        revision=row["revision"],
    )


def _dump_models(models: Sequence[ToolCall] | Sequence[ToolResult]) -> str:
    return json.dumps(
        [model.model_dump(mode="json") for model in models],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _required_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} cannot be empty")
    return normalized


def _optional_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    return _required_identifier(value, "conversation_id")


__all__ = ["SQLiteCheckpointStore"]
