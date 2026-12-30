"""授权、约定版本、查证认领和投递共用一个 SQLite 写事务边界。"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite

from app.connectors.store import ConnectorError, ConnectorStore

from .resources import (
    ACCOUNT_JOIN,
    QUEUE_ORDER,
    attach_budget,
    bind_budget,
    charge,
    shared_budget,
    urgent_at,
)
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
SCAN_PERIOD = timedelta(seconds=5)
_LEASE = timedelta(seconds=60)
_FRESH = timedelta(seconds=15)
_LATE = timedelta(seconds=10)
_HISTORY = (
    """
SELECT m.*, b.*, u.blocked, a.first_pending_at, a.channel, a.opened_at, a.handled_at,
       a.observations, r.scope, r.observation, gm.goal_id
FROM mandate_checks m
"""
    + ACCOUNT_JOIN
    + """
LEFT JOIN mandate_usage u ON u.id=m.id AND u.version=m.version
LEFT JOIN mandate_reviews r USING(id,version)
LEFT JOIN mandate_activity a USING(id,version)
LEFT JOIN mandate_goal_members gm ON gm.mandate_id=m.id
"""
)
_INVALID_WINDOW = (
    ZoneInfoNotFoundError,
    AttributeError,
    TypeError,
    ValueError,
    OverflowError,
)


def _public(row: aiosqlite.Row) -> dict[str, Any]:
    result = dict(row)
    attach_budget(result)
    del result["lease"], result["lease_until"]
    result["timing"] = json.loads(row["timing"]) if row["timing"] else None
    scope = result.pop("scope", None)
    observation = result.pop("observation", None)
    if scope:
        target = json.loads(scope)
        fact = json.loads(observation) if observation and row["checked_at"] else {}
        affected = fact.get("affected", [])
        items = {t["task_id"]: t for t in target["items"] + target["dependents"]}
        result.update(
            target=target["target"],
            path=target["items"][0]["path"],
            affected_task_ids=affected,
            changed_task_ids=fact.get("changed", []),
            affected=[
                {
                    "task_id": key,
                    "path": items[key]["path"],
                    "input_path": items[key].get("input_path"),
                }
                for key in affected
                if key in items
            ],
        )
    for key in (
        "channel",
        "first_pending_at",
        "opened_at",
        "handled_at",
        "observations",
        "goal_id",
    ):
        if result.get(key) is None:
            result.pop(key, None)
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

    def read_timeout(self, claim: dict[str, Any]) -> float:
        remaining = datetime.fromisoformat(claim["until"]) - self.clock()
        return max(0.0, min(50.0, remaining.total_seconds()))

    async def initialize(self, *, disable_reviews: bool = False) -> None:
        async with aiosqlite.connect(self.store.database) as db:
            await db.executescript(SCHEMA)
        if disable_reviews:
            async with self.store.transaction() as db:
                await db.execute(
                    _END + " WHERE provider='delivery' AND state!='finished'",
                    ("disabled", self.clock().isoformat()),
                )

    async def recover(self) -> None:
        # 只有获得本机宿主执行权后才可回收旧认领。已交付但未知的记录不再投递。
        async with self.store.transaction() as db:
            await db.execute(
                "UPDATE mandate_checks SET state='scheduled',lease=NULL,"
                "lease_until=NULL WHERE state='checking'"
            )

    async def resources(self) -> dict:
        async with aiosqlite.connect(self.store.database) as db:
            db.row_factory = aiosqlite.Row
            return await shared_budget(db, self.clock())

    @staticmethod
    async def _close_elapsed(db, stamp):
        await db.execute(
            _END + " WHERE state!='finished' AND until<=? AND grant_id IN "
            "(SELECT id FROM connector_grants WHERE expires_at<=?)",
            ("expired", stamp, stamp, stamp),
        )
        await db.execute(
            _END + " WHERE state!='finished' AND until<=?",
            ("missed", stamp, stamp),
        )

    @asynccontextmanager
    async def current_snapshot(self):
        """唤醒后桌面可能早于扫描器读取。仅在存在过窗项时进入写事务。"""
        async with aiosqlite.connect(self.store.database) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN")
            now = self.clock()
            if not await db.execute_fetchall(
                "SELECT 1 FROM mandate_checks WHERE state!='finished' AND until<=? "
                "LIMIT 1",
                (now.isoformat(),),
            ):
                yield db, now
                return
        async with self.store.transaction() as db:
            now = self.clock()
            await self._close_elapsed(db, now.isoformat())
            yield db, now

    async def list(self, *, opportunities: bool = False) -> list[dict[str, Any]]:
        if not opportunities:
            async with self.current_snapshot() as (db, _):
                return await self.current(db)
        async with aiosqlite.connect(self.store.database) as db:
            db.row_factory = aiosqlite.Row
            # 包含从未唤醒、约定之后才改约的旧版本。提前取消的约定不入分母。
            rows = await db.execute_fetchall(
                _HISTORY + " WHERE due_at<=? AND "
                "(stopped_at IS NULL OR stopped_at>=due_at) ORDER BY due_at,m.id",
                (self.clock().isoformat(),),
            )
            return [_public(row) for row in rows]

    @staticmethod
    async def current(db, goal_id=None):
        rows = await db.execute_fetchall(
            _HISTORY + " WHERE (? IS NULL OR gm.goal_id=?) AND NOT EXISTS "
            "(SELECT 1 FROM mandate_checks n "
            "WHERE m.id=n.id AND m.version<n.version) ORDER BY due_at,m.id",
            (goal_id, goal_id),
        )
        return [_public(row) for row in rows]

    async def _insert(
        self, db, mid, version, gid, due_at, until, timezone, timing, *, scope=None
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
        if scope is None:
            grants = await db.execute_fetchall(_GRANT, (gid,))
            if not grants or grants[0]["expires_at"] < end:
                raise ConnectorError("请授权后台读取，授权需覆盖整个补查窗口。")
            provider = grants[0]["provider"]
        else:
            provider = "delivery"
            if until.astimezone(UTC) > now + timedelta(days=30):
                raise ConnectorError("本次交付复核授权最长 30 天。")
            existing = await db.execute_fetchall(
                "SELECT 1 FROM mandate_reviews r "
                "JOIN mandate_checks m USING(id,version)"
                " WHERE r.task_id=? AND m.due_at=?"
                " AND (m.state!='finished' OR m.stop_reason='dispatched')",
                (scope["target"]["task_id"], due),
            )
            if existing:
                raise ConnectorError("该任务在此时点已有跟进。")
        try:
            await db.execute(
                "INSERT INTO mandate_checks "
                "(id,version,grant_id,provider,due_at,until,timezone,timing,created_at)"
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    mid,
                    version,
                    gid,
                    provider,
                    due,
                    end,
                    timezone,
                    data,
                    now.isoformat(),
                ),
            )
        except aiosqlite.IntegrityError:
            raise ConnectorError("该授权在此时点已有跟进。") from None
        if scope is not None:
            await db.execute(
                "INSERT INTO mandate_reviews(id,version,task_id,scope) VALUES(?,?,?,?)",
                (mid, version, scope["target"]["task_id"], json.dumps(scope)),
            )
        return await self._detail(db, mid, version)

    @staticmethod
    async def _detail(db, mid, version):
        rows = await db.execute_fetchall(
            _HISTORY + " WHERE m.id=? AND m.version=?", (mid, version)
        )
        return _public(rows[0])

    @staticmethod
    async def _get(db, mid, version) -> aiosqlite.Row:
        rows = await db.execute_fetchall(
            "SELECT * FROM mandate_checks WHERE id=? AND version=?", (mid, version)
        )
        if not rows:
            raise ConnectorError("跟进不存在或约定已更新。")
        return rows[0]

    async def create(
        self, gid, due_at, until, timezone, timing, *, scope=None, budget=None
    ) -> dict[str, Any]:
        async with self.store.transaction() as db:
            mid = uuid4().hex
            await bind_budget(db, mid, budget=budget)
            return await self._insert(
                db, mid, 1, gid, due_at, until, timezone, timing, scope=scope
            )

    async def update(
        self, mid, version, action, due_at, until, timezone, timing, *, scope=None
    ) -> dict[str, Any]:
        reasons = {
            "stop": "stopped",
            "handled": "handled",
            "reschedule": "rescheduled",
            "revoke": "revoked",
        }
        if action not in reasons:
            raise ConnectorError("不支持这个跟进操作。")
        async with self.store.transaction() as db:
            row = await self._get(db, mid, version)
            if action == "revoke" and row["provider"] != "delivery":
                raise ConnectorError("请从连接设置撤销该对象的授权。")
            members = await db.execute_fetchall(
                "SELECT goal_id FROM mandate_goal_members WHERE mandate_id=?", (mid,)
            )
            if members:
                if action == "reschedule":
                    raise ConnectorError("请先停止持续委托，再确认新的跟进时点。")
                if action == "handled":
                    await self._record(db, mid, version, "handled_at")
                await self.finish_goal(db, members[0]["goal_id"], action)
                return await self._detail(db, mid, version)
            if action == "handled":
                await self._record(db, mid, version, "handled_at")
                if row["stop_reason"] == "dispatched":
                    return await self._detail(db, mid, version)
            if row["state"] == "finished":
                raise ConnectorError("跟进已结束或已改约，请刷新。")
            await db.execute(
                _END + " WHERE id=? AND version=?",
                (reasons[action], self.clock().isoformat(), mid, version),
            )
            if action == "reschedule":
                if (scope is not None) != (row["provider"] == "delivery"):
                    raise ConnectorError("请重新确认交付复核范围。")
                updated = await self._insert(
                    db,
                    mid,
                    version + 1,
                    uuid4().hex if scope else row["grant_id"],
                    due_at,
                    until,
                    timezone,
                    timing,
                    scope=scope,
                )
                if scope:
                    # 已经确认的旧版失效仍然有效，改约不会默许引用新版。
                    await db.execute(
                        "UPDATE mandate_reviews SET observation=("
                        "SELECT observation FROM mandate_reviews WHERE id=? "
                        "AND version=? AND json_extract(observation,'$.status')="
                        "'unsatisfied') WHERE id=? AND version=?",
                        (mid, version, mid, version + 1),
                    )
                return updated
            return await self._detail(db, mid, version)

    async def finish_goal(self, db, goal_id, action):
        if action not in ("handled", "stop"):
            raise ConnectorError("请选择已处理或停止。")
        reason = "handled" if action == "handled" else "stopped"
        await db.execute(
            "UPDATE mandate_goals SET stop_reason=?,stopped_at=? "
            "WHERE id=? AND stop_reason IS NULL",
            (reason, self.clock().isoformat(), goal_id),
        )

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

    async def due(self) -> list[tuple[str, int, str, str | None]]:
        """先查临近截止项。同一连接共用一个执行位，独立授权按授权区分。"""
        async with self.store.transaction() as db:
            now = self.clock()
            stamp = now.isoformat()
            await self._close_elapsed(db, stamp)
            rows = await db.execute_fetchall(
                "SELECT m.id,m.version,COALESCE(g.connection_id,m.grant_id) source,"
                "CASE WHEN m.provider!='delivery' THEN m.until END read_until "
                "FROM mandate_checks m "
                + ACCOUNT_JOIN
                + "LEFT JOIN connector_grants g "
                "ON m.grant_id=g.id WHERE m.due_at<=:stamp AND "
                "(m.state='scheduled' OR "
                "(m.state='checking' AND m.lease_until<=:stamp)) " + QUEUE_ORDER,
                {"stamp": stamp, "urgent": urgent_at(now)},
            )
            return [(r["id"], r["version"], r["source"], r["read_until"]) for r in rows]

    async def _allowed(self, db, row, stamp):
        gid = row["grant_id"]
        if row["provider"] == "delivery":
            # 此授权只适用于一个约定版本，撤销直接终止对应检查。
            grants = await db.execute_fetchall(
                "SELECT 1 FROM mandate_reviews WHERE id=? AND version=?",
                (row["id"], row["version"]),
            )
        else:
            grants = await db.execute_fetchall(_GRANT, (gid,))
        if not grants:
            reason = "revoked"
        elif row["provider"] != "delivery" and grants[0]["expires_at"] <= stamp:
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
    async def _afford(db, row, now, kind, *, preview=False) -> bool:
        blocked = await charge(db, row, now, kind, preview=preview)
        if blocked == kind:
            await db.execute(
                _END + " WHERE id=? AND version=?",
                ("budget_exhausted", now.isoformat(), row["id"], row["version"]),
            )
        elif blocked and row["state"] == "checking":
            # 过期租约重试被日额度暂缓，状态恢复为等候检查。
            await db.execute(
                "UPDATE mandate_checks SET state='scheduled',lease=NULL,"
                "lease_until=NULL WHERE id=? AND version=?",
                (row["id"], row["version"]),
            )
        return not blocked

    async def _claim(self, db, row, now) -> dict[str, Any] | None:
        # 已登记的失效证据在局部恢复、改约与领取时只复用，不再读取文件。
        staged = row["provider"] == "delivery" and await db.execute_fetchall(
            "SELECT 1 FROM mandate_reviews WHERE id=? AND version=? "
            "AND json_extract(observation,'$.status')='unsatisfied'",
            (row["id"], row["version"]),
        )
        kind = "rechecks" if row["started_at"] else "checks"
        if not staged and not await self._afford(db, row, now, kind):
            return None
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

    async def begin_read(self, claim) -> None:
        """跨越实际尝试边界后，下一次调用按重试计；旧租约不得消耗新认领。"""
        async with self.store.transaction() as db:
            await self.check_active(db, claim)
            cursor = await db.execute(
                "UPDATE mandate_usage SET funded=0 "
                "WHERE id=? AND version=? AND funded=1",
                (claim["id"], claim["version"]),
            )
            if not cursor.rowcount:
                raise ConnectorError("跟进没有有效的读取额度。")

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

    async def review(self, mid, version):
        """只供宿主恢复，完整范围和中间观察不经 RPC 返回。"""
        async with aiosqlite.connect(self.store.database) as db:
            db.row_factory = aiosqlite.Row
            rows = await db.execute_fetchall(
                _HISTORY + " WHERE m.id=? AND m.version=?", (mid, version)
            )
            if not rows or not rows[0]["scope"]:
                return None
            row = rows[0]
            return (json.loads(row["scope"]), json.loads(row["observation"] or "null"))

    async def guard_review(self, claim, *, stage=None):
        """短事务登记即将提交的失效范围。中断后可辨认本轮已写入的任务。"""
        async with self.store.transaction() as db:
            await self.check_active(db, claim)
            if stage is not None:
                await db.execute(
                    "UPDATE mandate_reviews SET observation=? WHERE id=? AND version=?",
                    (json.dumps(stage), claim["id"], claim["version"]),
                )
                # 观察归产生它的约定。改约和部分写入后的恢复只复用该证据。
                await db.execute(
                    "INSERT INTO mandate_activity(id,version,observations) "
                    "VALUES(?,?,1) ON CONFLICT(id,version) DO UPDATE "
                    "SET observations=observations+1",
                    (claim["id"], claim["version"]),
                )

    async def cancel_review(self, claim):
        async with self.store.transaction() as db:
            stamp = self.clock().isoformat()
            await db.execute(
                _END + " WHERE id=? AND version=? AND lease=?",
                (
                    "missed" if stamp >= claim["until"] else "revoked",
                    stamp,
                    claim["id"],
                    claim["version"],
                    claim["lease"],
                ),
            )

    async def decide(self, claim, fact, *, dispatch=False, reread=True):
        async with self.store.transaction() as db:
            row = await self._get(db, claim["id"], claim["version"])
            stamp = self.clock().isoformat()
            if row["lease"] != claim["lease"] or row["lease_until"] <= stamp:
                return
            if not await self._allowed(db, row, stamp):
                return
            satisfied = fact["status"] == "satisfied"
            await db.execute(
                "INSERT INTO mandate_activity(id,version,first_pending_at,observations)"
                " VALUES(?,?,?,?) ON CONFLICT(id,version) DO UPDATE SET "
                "first_pending_at=coalesce(first_pending_at,excluded.first_pending_at),"
                "observations=observations+excluded.observations",
                (row["id"], row["version"], None if satisfied else stamp, int(reread)),
            )
            if row["provider"] == "delivery":
                await db.execute(
                    "UPDATE mandate_reviews SET observation=? WHERE id=? AND version=?",
                    (json.dumps(fact), row["id"], row["version"]),
                )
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
            if not satisfied:
                updated = await self._get(db, row["id"], row["version"])
                now = datetime.fromisoformat(stamp)
                if dispatch:
                    return await self._dispatch(db, updated, now)
                # 静默委托不等待桌面领取。这里只预检，实际投递时才扣提醒额度。
                await self._afford(db, updated, now, "notifications", preview=True)

    async def take(self, expected: str | None = None) -> dict[str, Any] | None:
        """返回一条待交付通知或一个重查认领。先提交送达未知，再向桌面返回。"""
        async with self.store.transaction() as db:
            # 一次轮询先清掉超窗项。到期早的待发项优先，重查只取原通知。
            now = self.clock()
            stamp = now.isoformat()
            await self._close_elapsed(db, stamp)
            rows = await db.execute_fetchall(
                "SELECT m.* FROM mandate_checks m "
                + ACCOUNT_JOIN
                + "WHERE m.state='pending' AND m.due_at<=:stamp "
                "AND (:expected IS NULL OR m.notification_id=:expected) " + QUEUE_ORDER,
                {"stamp": stamp, "urgent": urgent_at(now), "expected": expected},
            )
            for index, row in enumerate(rows):
                if index:
                    # 前一项耗尽可能同时停止同目标下其他成员。
                    row = await self._get(db, row["id"], row["version"])
                    if row["state"] != "pending":
                        continue
                now = self.clock()
                stamp = now.isoformat()
                grant = await self._allowed(db, row, stamp)
                if not grant:
                    continue
                if row["provider"] == "delivery":
                    # 移出 SQLite 事务，在任务锁内复核授权，按原认领提交。
                    if await self._afford(db, row, now, "notifications", preview=True):
                        claim = await self._claim(db, row, now)
                        if claim:
                            return claim
                    continue
                latest = json.loads(grant["latest"]) if grant["latest"] else {}
                age = now - datetime.fromisoformat(row["checked_at"])
                latest_at = latest.get("observed_at", "")
                changed = latest_at > row["observed_at"] or (
                    latest_at == row["observed_at"]
                    and latest["status"] != row["status"]
                )
                if timedelta() <= age < _FRESH and not changed:
                    sent = await self._dispatch(db, row, now)
                    if sent:
                        return sent
                    continue
                if expected:
                    return None
                if not await self._afford(db, row, now, "notifications", preview=True):
                    continue
                # 有其他可领取的通知时将旧证据交还扫描器，保留原通知 ID。
                # 已不足一次扫描周期或同一授权连续到点时，优先重查临期项。
                fresh = (now - _FRESH).isoformat()
                other_ready = any(
                    other["grant_id"] != row["grant_id"]
                    and other["until"] > stamp
                    and (
                        other["provider"] == "delivery"
                        or fresh < other["checked_at"] <= stamp
                    )
                    for other in rows[index + 1 :]
                )
                if not other_ready or (
                    datetime.fromisoformat(row["until"]) - now <= SCAN_PERIOD
                ):
                    claim = await self._claim(db, row, now)
                    if claim:
                        return claim
                    continue
                await db.execute(
                    "UPDATE mandate_checks SET state='scheduled' "
                    "WHERE id=? AND version=?",
                    (row["id"], row["version"]),
                )
            return None

    async def _dispatch(self, db, row, now):
        if not await self._afford(db, row, now, "notifications"):
            return None
        stamp = now.isoformat()
        await db.execute(
            "UPDATE mandate_checks SET state='finished',stop_reason='dispatched',"
            "delivery='unknown',stopped_at=?,dispatched_at=? "
            "WHERE id=? AND version=?",
            (stamp, stamp, row["id"], row["version"]),
        )
        return dict(row)

    async def ack(self, notification_id: str, channel: str | None = None) -> None:
        async with self.store.transaction() as db:
            cursor = await db.execute(
                "UPDATE mandate_checks SET delivery='acknowledged',acknowledged_at=? "
                "WHERE notification_id=? AND delivery='unknown'",
                (self.clock().isoformat(), notification_id),
            )
            if cursor.rowcount and channel:
                await db.execute(
                    "INSERT INTO mandate_activity(id,version,channel) "
                    "SELECT id,version,? FROM mandate_checks WHERE notification_id=? "
                    "ON CONFLICT(id,version) DO UPDATE SET channel=excluded.channel",
                    (channel, notification_id),
                )

    async def _record(self, db, mid, version, column):
        if column not in ("opened_at", "handled_at"):
            raise ValueError("Invalid activity")
        await db.execute(
            f"INSERT INTO mandate_activity(id,version,{column}) VALUES(?,?,?) "
            f"ON CONFLICT(id,version) DO UPDATE SET {column}=coalesce("
            f"{column},excluded.{column})",
            (mid, version, self.clock().isoformat()),
        )

    async def opened(self, mid, version):
        async with self.store.transaction() as db:
            row = await self._get(db, mid, version)
            if row["stop_reason"] == "dispatched":
                await self._record(db, mid, version, "opened_at")
            return row["stop_reason"] in (None, "dispatched", "satisfied")
