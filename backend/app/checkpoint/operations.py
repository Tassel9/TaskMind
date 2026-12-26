"""Durable dispatch rights shared by every branch of a recovery chain."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

import aiosqlite

from app.models.types import ToolResult
from app.verification import FrozenDelivery, workspace_id

OPERATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_operation_scopes (
    run_id TEXT PRIMARY KEY,
    root_run_id TEXT NOT NULL,
    parent_run_id TEXT,
    legacy INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_operation_scope_root
ON run_operation_scopes(root_run_id);

CREATE TABLE IF NOT EXISTS tool_operations (
    operation_id TEXT PRIMARY KEY,
    root_run_id TEXT NOT NULL,
    action_index INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    workspace TEXT,
    relative_path TEXT,
    target_digest TEXT NOT NULL,
    target_version TEXT,
    state TEXT NOT NULL CHECK (state IN ('unknown','confirmed','no_effect')),
    result_json TEXT,
    dispatched_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE(root_run_id, action_index)
);
CREATE TRIGGER IF NOT EXISTS delete_checkpoint_operations
AFTER DELETE ON run_checkpoints BEGIN
    DELETE FROM tool_operations WHERE run_id = OLD.run_id;
    DELETE FROM run_operation_scopes WHERE run_id = OLD.run_id;
END;
"""


@dataclass(frozen=True, slots=True)
class ToolOperation:
    operation_id: str
    root_run_id: str
    action_index: int
    run_id: str
    call_id: str
    tool_name: str
    workspace: str | None
    relative_path: str | None
    target_digest: str
    target_version: str | None
    state: str
    result: ToolResult | None

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> ToolOperation:
        return cls(
            operation_id=row["operation_id"],
            root_run_id=row["root_run_id"],
            action_index=row["action_index"],
            run_id=row["run_id"],
            call_id=row["call_id"],
            tool_name=row["tool_name"],
            workspace=row["workspace"],
            relative_path=row["relative_path"],
            target_digest=row["target_digest"],
            target_version=row["target_version"],
            state=row["state"],
            result=(
                ToolResult.model_validate_json(row["result_json"])
                if row["result_json"]
                else None
            ),
        )


async def bind_scope(
    database: aiosqlite.Connection, run_id: str, parent: str | None
) -> None:
    # Old databases only tracked a whole batch. There is no proof that a
    # pending call in one of those checkpoints was never dispatched.
    if parent is not None:
        await database.execute(
            """INSERT OR IGNORE INTO run_operation_scopes
               (run_id,root_run_id,legacy) VALUES (?, ?, 1)""",
            (parent, parent),
        )
    await database.execute(
        """INSERT OR IGNORE INTO run_operation_scopes
           (run_id,root_run_id,parent_run_id,legacy)
           VALUES (?, COALESCE((SELECT root_run_id FROM run_operation_scopes
                                WHERE run_id = ?), ?), ?,
                      COALESCE((SELECT legacy FROM run_operation_scopes
                                WHERE run_id = ?), 0))""",
        (run_id, parent, run_id, parent, parent),
    )


async def claim_dispatch(
    database: aiosqlite.Connection,
    *,
    run_id: str,
    call_id: str,
    tool_name: str,
    workspace: str | None,
    relative_path: str | None,
    target_digest: str,
    target_version: str | None,
    supported: bool,
) -> tuple[ToolOperation, bool]:
    """Return the prior operation or commit a single dispatch right.

    The caller holds BEGIN IMMEDIATE until the insertion commits. The sequence
    is host assigned. A recovery request cannot allocate a fresh sequence for
    the same destination by changing call IDs, order or presentation fields.
    """
    cursor = await database.execute(
        """SELECT s.root_run_id, s.legacy, c.delivery_json FROM run_operation_scopes s
           JOIN run_checkpoints c ON c.run_id = s.run_id
           WHERE s.run_id = ? AND c.status = 'running'""",
        (run_id,),
    )
    scope = await cursor.fetchone()
    if scope is None or scope["legacy"]:
        raise ValueError("recovery_unverified: no reliable dispatch history")
    root = scope["root_run_id"]
    recovering = root != run_id
    if recovering and workspace and scope["delivery_json"]:
        frozen = FrozenDelivery.model_validate_json(scope["delivery_json"])
        if (
            frozen.workspace_id != workspace_id(workspace)
            or os.path.normcase(frozen.requirement.path)
            != os.path.normcase(relative_path or "")
            or (tool_name == "artifact_publish" and frozen.requirement.publish is False)
        ):
            raise ValueError("recovery_unverified: outside frozen delivery scope")
    cursor = await database.execute(
        """SELECT * FROM tool_operations
           WHERE root_run_id = ? AND state != 'no_effect' AND tool_name = ?
           ORDER BY action_index DESC""",
        (root, tool_name),
    )
    # SQLite NOCASE handles ASCII only. Use the host's case and separator
    # rules for all paths, including non-ASCII Windows workspaces.
    previous = next(
        (
            row
            for row in await cursor.fetchall()
            if os.path.normcase(row["relative_path"] or "")
            == os.path.normcase(relative_path or "")
        ),
        None,
    )
    if previous is not None and (recovering or previous["state"] == "unknown"):
        prior = ToolOperation.from_row(previous)
        if (
            os.path.normcase(prior.workspace or "") != os.path.normcase(workspace or "")
            or prior.target_digest != target_digest
        ):
            raise ValueError(
                "recovery_unverified: changed workspace or operation target; "
                "verify before retry"
            )
        return prior, False
    if recovering and not supported:
        raise ValueError(
            "recovery_unsupported: tool has no safe recovery protocol; "
            "verify before retry"
        )
    if recovering and workspace:
        cursor = await database.execute(
            """SELECT workspace, state FROM tool_operations
               WHERE root_run_id = ? AND state != 'no_effect'""",
            (root,),
        )
        for row in await cursor.fetchall():
            if row["state"] == "unknown":
                raise ValueError("recovery_unverified: unresolved prior dispatch")
            if row["workspace"] and os.path.normcase(
                row["workspace"]
            ) != os.path.normcase(workspace):
                raise ValueError("recovery_unverified: workspace changed")

    operation_id = uuid4().hex
    await database.execute(
        """INSERT INTO tool_operations
           (operation_id, root_run_id, action_index, run_id, call_id, tool_name,
            workspace, relative_path, target_digest, target_version, state,
            dispatched_at)
           SELECT ?, ?, COALESCE(MAX(action_index), 0) + 1, ?, ?, ?, ?, ?, ?, ?,
                  'unknown', ?
           FROM tool_operations WHERE root_run_id = ?""",
        (
            operation_id,
            root,
            run_id,
            call_id,
            tool_name,
            workspace,
            relative_path,
            target_digest,
            target_version,
            datetime.now(UTC).isoformat(),
            root,
        ),
    )
    cursor = await database.execute(
        "SELECT * FROM tool_operations WHERE operation_id = ?", (operation_id,)
    )
    return ToolOperation.from_row(await cursor.fetchone()), True
