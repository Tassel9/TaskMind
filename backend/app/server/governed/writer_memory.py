"""One explicit writing preference per authenticated private workspace."""

from __future__ import annotations

import asyncio
from contextlib import closing
from pathlib import Path

from app.server.rpc import INVALID_STATE, JsonRpcError, RpcErrorCode

from .database import connect
from .identity import AuthenticationError
from .session import ServerSession


def _read_or_replace(session: ServerSession, update: dict | None) -> dict:
    # Logout, account disable and edits on another client serialize with updates.
    writing = update is not None
    with session.store.authorized(session.token, write=writing) as (db, user):
        if user != session.principal:
            raise AuthenticationError
        key = user.user_id, user.workspace_id
        row = db.execute(
            "SELECT revision,text FROM writer_memory "
            "WHERE user_id=? AND workspace_id=?",
            key,
        ).fetchone()
        current = dict(row) if row else {"revision": 0, "text": ""}
        if update is None:
            return current
        if current["revision"] != update["revision"]:
            raise JsonRpcError(INVALID_STATE, "reload writing preference")
        # Retain the revision after clearing, so stale writers cannot restore it.
        revision = current["revision"] + 1
        db.execute(
            "INSERT INTO writer_memory VALUES(?,?,?,?) "
            "ON CONFLICT(user_id,workspace_id) DO UPDATE SET "
            "revision=excluded.revision, text=excluded.text",
            (*key, revision, update["text"]),
        )
        return {"revision": revision, "text": update["text"]}


def register(dispatcher, accounts: Path) -> None:
    with closing(connect(accounts)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS writer_memory(
                user_id TEXT NOT NULL REFERENCES users(user_id),
                workspace_id TEXT NOT NULL,
                revision INTEGER NOT NULL, text TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id)
            )
        """)

    async def access(ctx, update=None):
        if ctx.request_id is None or not ctx.principal:
            raise JsonRpcError(INVALID_STATE, "authenticated request required")
        try:
            return await asyncio.to_thread(
                _read_or_replace, ctx.connection.session, update
            )
        except AuthenticationError:
            raise JsonRpcError(INVALID_STATE, "session expired") from None

    async def get(params, ctx):
        if params:
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "unexpected fields")
        return await access(ctx)

    async def replace(params, ctx):
        text = params.get("text")
        if (
            set(params) != {"revision", "text"}
            or type(params["revision"]) is not int
            or params["revision"] < 0
            or not isinstance(text, str)
            or len(text) > 1000
            or any(not c.isprintable() and c not in "\n\r\t\u3000" for c in text)
        ):
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "invalid preference")
        return await access(ctx, params)

    dispatcher.register("writer.memory.get", get)
    dispatcher.register("writer.memory.set", replace)
