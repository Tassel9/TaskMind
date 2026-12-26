"""The budget ledger shares a recovery root with tool dispatch receipts."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime

import aiosqlite

from app.models.types import ModelUsage

MODEL_REQUEST_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_requests (
    request_id TEXT PRIMARY KEY,
    root_run_id TEXT NOT NULL,
    owner_run_id TEXT NOT NULL,
    caller_run_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('main', 'summary')),
    attempted_at TEXT NOT NULL,
    model_calls INTEGER NOT NULL DEFAULT 1,
    chargeable_tokens INTEGER,
    usage_json TEXT,
    settled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_model_requests_root ON model_requests(root_run_id);
CREATE INDEX IF NOT EXISTS idx_model_requests_caller ON model_requests(caller_run_id);
CREATE TRIGGER IF NOT EXISTS delete_checkpoint_requests
AFTER DELETE ON run_checkpoints BEGIN
    DELETE FROM model_requests WHERE owner_run_id = OLD.run_id;
END;
"""


@dataclass(frozen=True)
class RequestTotals:
    calls: int
    tokens: int
    unknown: int


_AGGREGATE = """
    COALESCE(SUM(m.model_calls), 0) AS calls,
    COALESCE(SUM(m.chargeable_tokens), 0) AS tokens,
    COUNT(m.request_id) - COUNT(m.chargeable_tokens) AS unknown
"""


async def _totals(db: aiosqlite.Connection, run_id: str) -> tuple[str, RequestTotals]:
    cursor = await db.execute(
        f"""SELECT s.root_run_id, {_AGGREGATE}
           FROM run_operation_scopes s
           JOIN run_checkpoints c ON c.run_id = s.run_id
           LEFT JOIN model_requests m ON m.root_run_id = s.root_run_id
           WHERE s.run_id = ? AND c.status = 'running'
           GROUP BY s.root_run_id""",
        (run_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        raise ValueError("model request owner is no longer active")
    totals = RequestTotals(row["calls"], row["tokens"], row["unknown"])
    return row["root_run_id"], totals


class ModelRequestStore:
    """Persist a slot before dispatch. An absent receipt never refunds a call."""

    def __init__(
        self,
        connect: Callable[[], AbstractAsyncContextManager[aiosqlite.Connection]],
    ) -> None:
        self._connect = connect

    async def totals(self, run_id: str) -> RequestTotals:
        async with self._connect() as db:
            return (await _totals(db, run_id))[1]

    async def snapshot_for_trace(self, run_id: str) -> RequestTotals | None:
        """Read all attempts in the budget, including late receipts and delegates."""
        async with self._connect() as db:
            cursor = await db.execute(
                f"""SELECT {_AGGREGATE} FROM model_requests m
                    WHERE m.root_run_id = COALESCE(
                        (SELECT root_run_id FROM model_requests
                         WHERE caller_run_id = ? LIMIT 1),
                        (SELECT root_run_id FROM run_operation_scopes WHERE run_id = ?)
                    )""",
                (run_id, run_id),
            )
            row = await cursor.fetchone()
            if not row["calls"]:
                # Older traces and runs stopped before dispatch have no receipts.
                return None
            return RequestTotals(row["calls"], row["tokens"], row["unknown"])

    async def reserve(
        self,
        *,
        request_id: str,
        owner_run_id: str,
        caller_run_id: str,
        kind: str,
        may_dispatch: Callable[[RequestTotals], bool],
    ) -> bool:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            root, totals = await _totals(db, owner_run_id)
            if not may_dispatch(totals):
                await db.rollback()
                return False
            await db.execute(
                """INSERT INTO model_requests
                   (request_id, root_run_id, owner_run_id, caller_run_id, kind,
                    attempted_at) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    request_id,
                    root,
                    owner_run_id,
                    caller_run_id,
                    kind,
                    datetime.now(UTC).isoformat(),
                ),
            )
            await db.commit()
            return True

    async def settle(
        self, request_id: str, usage: ModelUsage, tokens: int | None
    ) -> None:
        # A late receipt is always attributed to its original reservation.
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE model_requests
                   SET model_calls = ?, chargeable_tokens = ?, usage_json = ?,
                       settled_at = ?
                   WHERE request_id = ? AND settled_at IS NULL""",
                (
                    max(1, usage.model_calls),
                    tokens,
                    usage.model_dump_json(include=set(ModelUsage.model_fields)),
                    datetime.now(UTC).isoformat(),
                    request_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("missing or already settled model reservation")
            await db.commit()
