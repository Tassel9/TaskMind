"""Connector 持久化。每次授权生成新 ID，旧授权与连接均不复用。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

ReadGuard = Callable[[aiosqlite.Connection], Awaitable[None]]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS connector_connections (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    identity TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_checked_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS connector_active_account
ON connector_connections(provider, identity)
WHERE status = 'connected';

CREATE TABLE IF NOT EXISTS connector_grants (
    id TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL REFERENCES connector_connections(id)
        ON DELETE CASCADE,
    label TEXT NOT NULL,
    target TEXT NOT NULL,
    anchor TEXT,
    expires_at TEXT NOT NULL,
    background INTEGER NOT NULL,
    latest TEXT
);

CREATE INDEX IF NOT EXISTS connector_grants_by_account
ON connector_grants(connection_id);
"""


class ConnectorError(Exception):
    """可直接展示给当前桌面用户的错误。"""


def now() -> datetime:
    return datetime.now(UTC)


class ConnectorStore:
    def __init__(self, database: Path) -> None:
        self.database = database

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self.database) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("BEGIN IMMEDIATE")
            yield db
            await db.commit()

    async def initialize(self) -> None:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.database) as db:
            await db.executescript(_SCHEMA)
        await self.expire()

    async def expire(self) -> None:
        async with self.transaction() as db:
            await db.execute(
                "DELETE FROM connector_grants WHERE expires_at<=?",
                (now().isoformat(),),
            )
            # 授权过程中异常退出时保留凭据清理入口，不自动重试登录。
            await db.execute(
                "UPDATE connector_connections SET status='cleanup_required' "
                "WHERE status='authorizing' AND created_at<?",
                ((now() - timedelta(minutes=10)).isoformat(),),
            )

    async def list_connections(self) -> list[dict[str, Any]]:
        await self.expire()
        async with aiosqlite.connect(self.database) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN")
            connections = await db.execute_fetchall(
                "SELECT id,provider,account,identity,status,created_at,last_checked_at "
                "FROM connector_connections WHERE status!='authorizing' "
                "ORDER BY created_at"
            )
            result = {row["id"]: dict(row, grants=[]) for row in connections}
            grants = await db.execute_fetchall(
                "SELECT id, connection_id, label, expires_at, background, latest "
                "FROM connector_grants WHERE expires_at>? ORDER BY rowid DESC",
                (now().isoformat(),),
            )
            for row in grants:
                item = dict(row)
                account = result.get(item.pop("connection_id"))
                if account is None:
                    continue
                item["background"] = bool(item["background"])
                if item["latest"]:
                    item["latest"] = json.loads(item["latest"])
                account["grants"].append(item)
            return list(result.values())

    async def add(
        self, cid: str, provider: str, account: str, identity: str, status: str
    ) -> None:
        async with self.transaction() as db:
            # 在领取待绑定凭据之前占用本库唯一的 QQ 连接位置，覆盖并发授权和清理。
            if provider == "qqmail" and await db.execute_fetchall(
                "SELECT 1 FROM connector_connections WHERE provider='qqmail' LIMIT 1"
            ):
                raise ConnectorError("已有 QQ 邮箱连接，请先断开原连接。")
            try:
                await db.execute(
                    "INSERT INTO connector_connections "
                    "(id, provider, account, identity, status, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (cid, provider, account, identity, status, now().isoformat()),
                )
            except aiosqlite.IntegrityError as exc:
                raise ConnectorError("这个账号或工作区已经连接。") from exc

    async def activate_mail(self, cid: str, account: str) -> None:
        async with self.transaction() as db:
            try:
                cursor = await db.execute(
                    "UPDATE connector_connections SET account=?,identity=?,"
                    "status='connected' WHERE id=? AND status='authorizing'",
                    (account, account.casefold(), cid),
                )
            except aiosqlite.IntegrityError as exc:
                raise ConnectorError("此邮箱账号已经连接。") from exc
            if not cursor.rowcount:
                raise ConnectorError("本次连接已结束。")

    async def connection(self, cid: str) -> aiosqlite.Row:
        async with aiosqlite.connect(self.database) as db:
            db.row_factory = aiosqlite.Row
            rows = await db.execute_fetchall(
                "SELECT * FROM connector_connections WHERE id=?",
                (cid,),
            )
            if not rows:
                raise ConnectorError("连接不存在或已断开。")
            return rows[0]

    async def disable(self, cid: str, *, reauth: bool = False) -> None:
        async with self.transaction() as db:
            if reauth:
                await db.execute(
                    "UPDATE connector_connections SET status='reauth' "
                    "WHERE id=? AND status='connected'",
                    (cid,),
                )
            else:
                await db.execute(
                    "UPDATE connector_connections SET status='cleanup_required' "
                    "WHERE id=?",
                    (cid,),
                )
            await db.execute(
                "DELETE FROM connector_grants WHERE connection_id=?", (cid,)
            )

    async def remove(self, cid: str) -> None:
        async with self.transaction() as db:
            await db.execute(
                "DELETE FROM connector_connections "
                "WHERE id=? AND status='cleanup_required'",
                (cid,),
            )

    async def grant(
        self,
        gid: str,
        cid: str,
        label: str,
        target: str,
        anchor: str | None,
        expires_at: datetime,
        background: bool,
    ) -> str:
        async with self.transaction() as db:
            if expires_at <= now():
                raise ConnectorError("授权时间已过，请重新选择时间。")
            # 重试同一对象的相同授权，不能产生一条额外的有效授权。
            existing = await db.execute_fetchall(
                "SELECT id FROM connector_grants WHERE connection_id=? "
                "AND target=? AND anchor IS ? AND background=? AND expires_at=?",
                (cid, target, anchor, background, expires_at.isoformat()),
            )
            if existing:
                return existing[0]["id"]
            cursor = await db.execute(
                "INSERT INTO connector_grants "
                "(id,connection_id,label,target,anchor,expires_at,background) "
                "SELECT ?,id,?,?,?,?,? FROM connector_connections "
                "WHERE id=? AND status='connected'",
                (gid, label, target, anchor, expires_at.isoformat(), background, cid),
            )
            if not cursor.rowcount:
                raise ConnectorError("连接已失效，请重新选择。")
            return gid

    async def require_grant(
        self, gid: str, background: bool, *, check: ReadGuard | None = None
    ) -> aiosqlite.Row:
        async with aiosqlite.connect(self.database) as db:
            db.row_factory = aiosqlite.Row
            rows = await db.execute_fetchall(
                "SELECT g.*, c.provider, c.identity, c.account "
                "FROM connector_grants g JOIN connector_connections c "
                "ON g.connection_id=c.id WHERE g.id=? AND c.status='connected' "
                "AND g.expires_at>?",
                (gid, now().isoformat()),
            )
            if not rows or (background and not rows[0]["background"]):
                raise ConnectorError("授权已到期、已撤销或不允许后台读取。")
            if check:
                await check(db)
            return rows[0]

    async def revoke(self, gid: str) -> None:
        async with self.transaction() as db:
            await db.execute("DELETE FROM connector_grants WHERE id=?", (gid,))

    async def save(
        self,
        gid: str,
        cid: str,
        observation: dict[str, Any],
        *,
        check: ReadGuard | None = None,
    ) -> None:
        # 事务内复核，撤权、到期和断开都优先于旧回包。
        async with self.transaction() as db:
            if check:
                await check(db)
            cursor = await db.execute(
                "UPDATE connector_grants SET latest=? "
                "WHERE id=? AND connection_id=? AND expires_at>? AND EXISTS "
                "(SELECT 1 FROM connector_connections "
                "WHERE id=? AND status='connected')",
                (
                    json.dumps(observation, ensure_ascii=False),
                    gid,
                    cid,
                    now().isoformat(),
                    cid,
                ),
            )
            if not cursor.rowcount:
                raise ConnectorError("授权已失效，核对结果已丢弃。")
            if observation["status"] != "unknown":
                await db.execute(
                    "UPDATE connector_connections SET last_checked_at=? WHERE id=?",
                    (observation["observed_at"], cid),
                )
