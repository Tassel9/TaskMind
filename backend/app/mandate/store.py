"""授权、约定版本、查证认领和投递共用一个 SQLite 写事务边界。"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite

from app.connectors.store import ConnectorError, ConnectorStore

from .schema import SCHEMA

_END = """
UPDATE mandate_checks SET state='finished', stop_reason=?, stopped_at=?,
    lease=NULL, lease_until=NULL,
    delivery=CASE WHEN delivery='pending' THEN 'cancelled' ELSE delivery END
"""
_GRANT = """
SELECT g.expires_at, c.provider, g.latest
FROM connector_grants g JOIN connector_connections c ON g.connection_id=c.id
WHERE g.id=? AND g.background=1 AND c.status='connected'
"""
_LEASE = timedelta(seconds=60)
_FRESH = timedelta(seconds=15)
_LATE = timedelta(seconds=10)
_INVALID_WINDOW = (
    ZoneInfoNotFoundError,
    AttributeError,
    TypeError,
    ValueError,
    OverflowError,
)


def _public(row: aiosqlite.Row) -> dict[str, Any]:
    result = dict(row)
    del result["lease"], result["lease_until"]
    result["timing"] = json.loads(row["timing"]) if row["timing"] else None
    started = row["started_at"]
    result["late"] = bool(
        started
        and datetime.fromisoformat(started) - datetime.fromisoformat(row["due_at"])
        > _LATE
    )
    return result


class MandateStore:
    def __init__(self, store: ConnectorStore, clock: Callable[[], datetime]):
        self.store = store
        self.clock = clock

    async def initialize(self) -> None:
        async with aiosqlite.connect(self.store.database) as db:
            await db.executescript(SCHEMA)

    async def recover(self) -> None:
        # 只有获得本机宿主执行权后才可回收旧认领。已交付但未知的记录不再投递。
        async with self.store.transaction() as db:
            await db.execute(
                "UPDATE mandate_checks SET state='scheduled',lease=NULL,"
                "lease_until=NULL WHERE state='checking'"
            )

    async def list(self, *, opportunities: bool = False) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.store.database) as db:
            db.row_factory = aiosqlite.Row
            if opportunities:
                # 包含从未唤醒、约定之后才改约的旧版本。提前取消的约定不入分母。
                rows = await db.execute_fetchall(
                    "SELECT * FROM mandate_checks WHERE due_at<=? AND "
                    "(stopped_at IS NULL OR stopped_at>=due_at) ORDER BY due_at,id",
                    (self.clock().isoformat(),),
                )
            else:
                rows = await db.execute_fetchall(
                    "SELECT * FROM mandate_checks m WHERE NOT EXISTS "
                    "(SELECT 1 FROM mandate_checks n "
                    "WHERE m.id=n.id AND m.version<n.version) ORDER BY due_at,id"
                )
            return [_public(row) for row in rows]

    async def _insert(
        self, db, mid, version, gid, due_at, until, timezone, timing
    ) -> dict[str, Any]:
        now = self.clock()
        try:
            ZoneInfo(timezone)
            if not (due_at.tzinfo and until.tzinfo):
                raise ValueError
            due = due_at.astimezone(UTC).isoformat()
            end = until.astimezone(UTC).isoformat()
            if not now.isoformat() < due < end:
                raise ValueError
            data = None if timing is None else json.dumps(timing, allow_nan=False)
        except _INVALID_WINDOW:
            raise ConnectorError("请指定有效时区、未来的核对时点及补查期限。") from None
        grants = await db.execute_fetchall(_GRANT, (gid,))
        if not grants or grants[0]["expires_at"] < end:
            raise ConnectorError("请为该对象授权后台读取，授权需覆盖整个补查窗口。")
        try:
            await db.execute(
                "INSERT INTO mandate_checks "
                "(id,version,grant_id,provider,due_at,until,timezone,timing,created_at)"
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    mid,
                    version,
                    gid,
                    grants[0]["provider"],
                    due,
                    end,
                    timezone,
                    data,
                    now.isoformat(),
                ),
            )
        except aiosqlite.IntegrityError:
            raise ConnectorError("该授权在此时点已有跟进。") from None
        return _public(await self._get(db, mid, version))

    @staticmethod
    async def _get(db, mid, version) -> aiosqlite.Row:
        rows = await db.execute_fetchall(
            "SELECT * FROM mandate_checks WHERE id=? AND version=?", (mid, version)
        )
        if not rows:
            raise ConnectorError("跟进不存在或约定已更新。")
        return rows[0]

    async def create(self, gid, due_at, until, timezone, timing) -> dict[str, Any]:
        async with self.store.transaction() as db:
            return await self._insert(
                db, uuid4().hex, 1, gid, due_at, until, timezone, timing
            )

    async def update(
        self, mid, version, action, due_at, until, timezone, timing
    ) -> dict[str, Any]:
        reasons = {"stop": "stopped", "handled": "handled", "reschedule": "rescheduled"}
        if action not in reasons:
            raise ConnectorError("不支持这个跟进操作。")
        async with self.store.transaction() as db:
            row = await self._get(db, mid, version)
            if row["state"] == "finished":
                raise ConnectorError("跟进已结束或已改约，请刷新。")
            await db.execute(
                _END + " WHERE id=? AND version=?",
                (reasons[action], self.clock().isoformat(), mid, version),
            )
            if action == "reschedule":
                return await self._insert(
                    db,
                    mid,
                    version + 1,
                    row["grant_id"],
                    due_at,
                    until,
                    timezone,
                    timing,
                )
            return _public(await self._get(db, mid, version))

    async def invalidate(self, gid: str, event_id: str, object_version: int) -> bool:
        """事件是失效提示。查证仍从获准来源获取，事件本身不能给出业务结论。"""
        async with self.store.transaction() as db:
            now = self.clock().isoformat()
            grants = await db.execute_fetchall(_GRANT, (gid,))
            if not grants or grants[0]["expires_at"] <= now:
                return False
            cursor = await db.execute(
                "INSERT OR IGNORE INTO mandate_events "
                "SELECT ?,?,? WHERE NOT EXISTS (SELECT 1 FROM mandate_events "
                "WHERE grant_id=? AND object_version>=?)",
                (gid, event_id, object_version, gid, object_version),
            )
            if not cursor.rowcount:
                return False
            await db.execute(
                "UPDATE mandate_checks SET state='scheduled',lease=NULL,"
                "lease_until=NULL WHERE grant_id=? AND state IN ('checking','pending')",
                (gid,),
            )
            return True

    async def due(self) -> list[tuple[str, int]]:
        async with self.store.transaction() as db:
            stamp = self.clock().isoformat()
            await db.execute(
                _END + " WHERE state!='finished' AND until<=?",
                ("missed", stamp, stamp),
            )
            rows = await db.execute_fetchall(
                "SELECT id,version FROM mandate_checks WHERE due_at<=? AND "
                "(state='scheduled' OR (state='checking' AND lease_until<=?)) "
                "ORDER BY due_at,id",
                (stamp, stamp),
            )
            return [(r["id"], r["version"]) for r in rows]

    async def _allowed(self, db, row, stamp):
        gid = row["grant_id"]
        grants = await db.execute_fetchall(_GRANT, (gid,))
        if not grants:
            reason = "revoked"
        elif grants[0]["expires_at"] <= stamp:
            reason = "expired"
        elif row["until"] <= stamp:
            reason = "missed"
        elif row["due_at"] > stamp:
            return None
        else:
            return grants[0]
        await db.execute(
            _END + " WHERE id=? AND version=?",
            (reason, stamp, row["id"], row["version"]),
        )
        return None

    @staticmethod
    async def _claim(db, row, now) -> dict[str, Any]:
        lease = uuid4().hex
        await db.execute(
            "UPDATE mandate_checks SET state='checking',lease=?,lease_until=?,"
            "started_at=COALESCE(started_at,?) WHERE id=? AND version=?",
            (
                lease,
                (now + _LEASE).isoformat(),
                now.isoformat(),
                row["id"],
                row["version"],
            ),
        )
        return dict(row, lease=lease)

    async def claim(self, mid: str, version: int) -> dict[str, Any] | None:
        async with self.store.transaction() as db:
            row = await self._get(db, mid, version)
            now = self.clock()
            stamp = now.isoformat()
            if row["state"] != "scheduled" and not (
                row["state"] == "checking" and row["lease_until"] <= stamp
            ):
                return None
            if await self._allowed(db, row, stamp):
                return await self._claim(db, row, now)
            return None

    async def check_active(self, db, claim) -> None:
        row = await self._get(db, claim["id"], claim["version"])
        stamp = self.clock().isoformat()
        if (
            row["lease"] != claim["lease"]
            or row["lease_until"] <= stamp
            or not row["due_at"] <= stamp < row["until"]
        ):
            raise ConnectorError("跟进已失效，丢弃旧结果。")

    async def decide(self, claim, fact) -> None:
        async with self.store.transaction() as db:
            row = await self._get(db, claim["id"], claim["version"])
            stamp = self.clock().isoformat()
            if row["lease"] != claim["lease"] or row["lease_until"] <= stamp:
                return
            if not await self._allowed(db, row, stamp):
                return
            satisfied = fact["status"] == "satisfied"
            delivery = "pending"
            if satisfied:
                delivery = "cancelled" if row["notification_id"] else "none"
            await db.execute(
                "UPDATE mandate_checks SET state=?,lease=NULL,lease_until=NULL,"
                "status=?,reason=?,observed_at=?,source_at=?,checked_at=?,"
                "stop_reason=?,stopped_at=?,delivery=?,"
                "notification_id=COALESCE(notification_id,?) WHERE id=? AND version=?",
                (
                    "finished" if satisfied else "pending",
                    fact["status"],
                    fact["reason"],
                    fact["observed_at"],
                    fact.get("source_at"),
                    stamp,
                    "satisfied" if satisfied else None,
                    stamp if satisfied else None,
                    delivery,
                    None if satisfied else uuid4().hex,
                    row["id"],
                    row["version"],
                ),
            )

    async def take(self, expected: str | None = None) -> dict[str, Any] | None:
        """返回一条待交付通知或一个重查认领。先提交送达未知，再向桌面返回。"""
        async with self.store.transaction() as db:
            rows = await db.execute_fetchall(
                "SELECT * FROM mandate_checks WHERE state='pending' AND due_at<=? "
                "AND (? IS NULL OR notification_id=?) ORDER BY due_at,id LIMIT 1",
                (self.clock().isoformat(), expected, expected),
            )
            if not rows:
                return None
            row = rows[0]
            now = self.clock()
            stamp = now.isoformat()
            grant = await self._allowed(db, row, stamp)
            if not grant:
                return None
            latest = json.loads(grant["latest"]) if grant["latest"] else {}
            age = now - datetime.fromisoformat(row["checked_at"])
            latest_at = latest.get("observed_at", "")
            changed = latest_at > row["observed_at"] or (
                latest_at == row["observed_at"] and latest["status"] != row["status"]
            )
            if age < timedelta() or age >= _FRESH or changed:
                if expected:
                    return None
                return await self._claim(db, row, now)
            await db.execute(
                "UPDATE mandate_checks SET state='finished',stop_reason='dispatched',"
                "delivery='unknown',stopped_at=?,dispatched_at=? "
                "WHERE id=? AND version=?",
                (stamp, stamp, row["id"], row["version"]),
            )
            return dict(row)

    async def ack(self, notification_id: str) -> None:
        async with self.store.transaction() as db:
            await db.execute(
                "UPDATE mandate_checks SET delivery='acknowledged',acknowledged_at=? "
                "WHERE notification_id=? AND delivery='unknown'",
                (self.clock().isoformat(), notification_id),
            )
