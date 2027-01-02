"""Immutable writer revisions, with an explicit authenticated release decision."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time
from uuid import uuid4

from app.server.rpc import INVALID_STATE, JsonRpcError, RpcErrorCode

from .database import connect


class Releases:
    def __init__(self, path: Path, agent):
        self.path = path
        self.agent = agent
        self.profile = agent.version
        self.lock = agent.release_lock

    def _change(self, action: str, actor: str, value: str):
        with closing(connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS agent_revisions(
                    version TEXT PRIMARY KEY, profile TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    created_by TEXT NOT NULL, created_at INTEGER NOT NULL,
                    status TEXT NOT NULL, updated_by TEXT NOT NULL,
                    updated_at INTEGER NOT NULL)
            """)
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS one_live_writer
                ON agent_revisions(status) WHERE status='published'
            """)
            now = int(time())
            if action == "startup":
                if (
                    self.profile
                    and not db.execute(
                        "SELECT 1 FROM agent_revisions LIMIT 1"
                    ).fetchone()
                ):
                    db.execute(
                        "INSERT INTO agent_revisions(version,profile,prompt,"
                        "created_by,created_at,status,updated_by,updated_at) "
                        "VALUES(?,?,?,?,?,'published',?,?)",
                        (
                            self.profile,
                            self.profile,
                            self.agent.prompt,
                            actor,
                            now,
                            actor,
                            now,
                        ),
                    )
            elif action == "agent.draft":
                version = "writer-" + uuid4().hex
                db.execute(
                    "INSERT INTO agent_revisions(version,profile,prompt,"
                    "created_by,created_at,status,updated_by,updated_at) "
                    "VALUES(?,?,?,?,?,'draft',?,?)",
                    (version, self.profile, value, actor, now, actor, now),
                )
                return {"version": version, "status": "draft"}
            elif action == "agent.publish":
                # Releasing an older prompt requires a new draft. A revoked
                # approval must not become valid again by reusing its version.
                db.execute(
                    "UPDATE agent_revisions SET status='retired',updated_by=?,"
                    "updated_at=? WHERE status='published'",
                    (actor, now),
                )
                changed = db.execute(
                    "UPDATE agent_revisions SET status='published',updated_by=?,"
                    "updated_at=? WHERE status='draft' AND version=? AND profile=?",
                    (actor, now, value, self.profile),
                )
                if not changed.rowcount:
                    raise JsonRpcError(INVALID_STATE, "draft unavailable")
            elif action == "agent.disable":
                disabled = db.execute(
                    "UPDATE agent_revisions SET status='disabled',updated_by=?,"
                    "updated_at=? WHERE version=? AND status='published'",
                    (actor, now, value),
                )
                if not disabled.rowcount:
                    raise JsonRpcError(INVALID_STATE, "published revision unavailable")
            elif action == "agent.revisions":
                return {
                    "revisions": [
                        dict(row)
                        for row in db.execute(
                            "SELECT version,profile,created_by,created_at,"
                            "status,updated_by,updated_at FROM agent_revisions "
                            "ORDER BY rowid DESC LIMIT 100"
                        )
                    ]
                }
            row = db.execute(
                "SELECT version,prompt,profile FROM agent_revisions "
                "WHERE status='published'"
            ).fetchone()
            return dict(row) if row else {"version": "", "prompt": "", "profile": ""}

    def _activate(self, row):
        # Missing configuration is reversible. Only an explicit disable or a
        # replacement release should invalidate jobs pinned to a live revision.
        unavailable = bool(row["version"]) and row["profile"] != self.profile
        self.agent.profile_unavailable = unavailable
        self.agent.version = "" if unavailable else row["version"]
        self.agent.prompt = "" if unavailable else row["prompt"]

    async def load(self):
        self._activate(await asyncio.to_thread(self._change, "startup", "server", ""))

    def register(self, dispatcher):
        for method in (
            "agent.draft",
            "agent.publish",
            "agent.disable",
            "agent.revisions",
        ):

            async def handle(params, ctx, method=method):
                if (
                    not ctx.principal
                    or not ctx.principal.is_admin
                    or ctx.request_id is None
                ):
                    raise JsonRpcError(INVALID_STATE, "administrator required")
                key = "prompt" if method == "agent.draft" else "version"
                fields = set() if method == "agent.revisions" else {key}
                value = params.get(key, "")
                if set(params) != fields or (
                    fields
                    and (
                        not isinstance(value, str)
                        or not value.strip()
                        or len(value) > 4000
                    )
                ):
                    raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "invalid revision")
                if not self.profile and method not in (
                    "agent.revisions",
                    "agent.disable",
                ):
                    raise JsonRpcError(INVALID_STATE, "server provider not configured")
                async with self.lock:
                    if not await ctx.connection.session.active():
                        raise JsonRpcError(INVALID_STATE, "session expired")
                    result = await asyncio.to_thread(
                        self._change,
                        method,
                        ctx.principal.user_id,
                        value,
                    )
                    if "prompt" in result:
                        self._activate(result)
                        return {
                            "version": self.agent.version,
                            "enabled": bool(self.agent.version),
                        }
                    return result

            dispatcher.register(method, handle)
