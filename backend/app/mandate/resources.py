"""委托共用按 UTC 日结算的本机额度。所有写操作由调用方持有 BEGIN IMMEDIATE。"""

from __future__ import annotations

from datetime import datetime, timedelta

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field

from app.connectors.store import ConnectorError


class Budget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    priority: int = Field(default=1, ge=0, le=2)
    checks: int = Field(default=64, ge=1, le=1000)
    rechecks: int = Field(default=16, ge=0, le=1000)
    notifications: int = Field(default=64, ge=0, le=1000)


DAILY = dict(checks=256, rechecks=128, notifications=128, model_calls=0)
RESERVED = dict(checks=16, rechecks=8, notifications=8, model_calls=0)
URGENT_SECONDS = 60
CHECK_SLOTS = 4

# 剩余一分钟内以最晚时点为先，普通队列先比较优先级。用同一规则取提醒。
QUEUE_ORDER = """
ORDER BY (m.until<=:urgent) DESC,
         CASE WHEN m.until<=:urgent THEN m.until END,
         b.priority DESC, m.until, m.due_at, m.id
"""
ACCOUNT_JOIN = """
LEFT JOIN mandate_budget_members bm ON bm.mandate_id=m.id
LEFT JOIN mandate_budgets b ON b.owner=bm.owner
"""


def urgent_at(now: datetime) -> str:
    return (now + timedelta(seconds=URGENT_SECONDS)).isoformat()


RESOURCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS mandate_budgets (
    owner TEXT PRIMARY KEY,
    priority INTEGER NOT NULL DEFAULT 1,
    max_checks INTEGER NOT NULL DEFAULT 64,
    max_rechecks INTEGER NOT NULL DEFAULT 16,
    max_notifications INTEGER NOT NULL DEFAULT 64,
    max_model_calls INTEGER NOT NULL DEFAULT 0,
    checks INTEGER NOT NULL DEFAULT 0,
    rechecks INTEGER NOT NULL DEFAULT 0,
    notifications INTEGER NOT NULL DEFAULT 0,
    model_calls INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS mandate_budget_members (
    mandate_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL REFERENCES mandate_budgets(owner)
);
CREATE INDEX IF NOT EXISTS mandate_by_owner ON mandate_budget_members(owner);
CREATE TABLE IF NOT EXISTS mandate_daily (
    day TEXT PRIMARY KEY,
    checks INTEGER NOT NULL DEFAULT 0,
    rechecks INTEGER NOT NULL DEFAULT 0,
    notifications INTEGER NOT NULL DEFAULT 0,
    model_calls INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS mandate_usage (
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    blocked TEXT,
    funded INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(id,version),
    FOREIGN KEY(id,version) REFERENCES mandate_checks(id,version) ON DELETE CASCADE
);

-- 升级前未记录的尝试无法逐笔还原。旧约定从升级后首次认领或交付起计。
INSERT OR IGNORE INTO mandate_budgets(owner)
    SELECT DISTINCT id FROM mandate_checks m
    WHERE NOT EXISTS (SELECT 1 FROM mandate_budget_members WHERE mandate_id=m.id);
INSERT OR IGNORE INTO mandate_budget_members(mandate_id,owner)
    SELECT DISTINCT id,id FROM mandate_checks;
"""


async def bind_budget(
    db: aiosqlite.Connection,
    mid: str,
    *,
    goal_id: str | None = None,
    budget: Budget | None = None,
) -> None:
    """创建时与约定同时持久化。改约沿用原 id，整个持续目标只建一个账户。"""
    owner = goal_id or mid
    policy = budget or Budget()
    await db.execute(
        "INSERT OR IGNORE INTO mandate_budgets "
        "(owner,priority,max_checks,max_rechecks,max_notifications) VALUES(?,?,?,?,?)",
        (owner, policy.priority, policy.checks, policy.rechecks, policy.notifications),
    )
    await db.execute(
        "INSERT INTO mandate_budget_members(mandate_id,owner) VALUES(?,?)",
        (mid, owner),
    )


def public_budget(row) -> dict:
    return {
        "priority": row["priority"],
        "limits": {k: row["max_" + k] for k in DAILY},
        "used": {k: row[k] for k in DAILY},
        "blocked": row["blocked"],
    }


async def read_budget(db: aiosqlite.Connection, goal_id: str, now: datetime) -> dict:
    """达成或耗尽初检额度优先。当前阻塞优先于旧窗口的提醒或重查额度。"""
    rows = await db.execute_fetchall(
        "SELECT b.*, (SELECT CASE WHEN m.stop_reason!='satisfied' "
        "OR m.stop_reason IS NULL THEN u.blocked END FROM mandate_budget_members a "
        "JOIN mandate_checks m ON a.mandate_id=m.id "
        "LEFT JOIN mandate_usage u USING(id,version) "
        "WHERE a.owner=b.owner AND (m.stop_reason='satisfied' OR "
        "m.stop_reason='budget_exhausted' OR "
        "(m.state!='finished' AND m.until>? AND u.blocked IS NOT NULL)) "
        "ORDER BY (m.stop_reason IS 'satisfied') DESC,(u.blocked IS 'checks') DESC,"
        "(m.state!='finished') DESC,m.until DESC,m.id LIMIT 1) AS blocked "
        "FROM mandate_budgets b WHERE b.owner=?",
        (now.isoformat(), goal_id),
    )
    if not rows:
        raise ConnectorError("跟进缺少预算记录。")
    return public_budget(rows[0])


async def shared_budget(db: aiosqlite.Connection, now: datetime) -> dict:
    day = now.date().isoformat()
    rows = await db.execute_fetchall("SELECT * FROM mandate_daily WHERE day=?", (day,))
    return {
        "day": day,
        "limits": DAILY.copy(),
        "used": {k: rows[0][k] if rows else 0 for k in DAILY},
        "reserved": RESERVED.copy(),
        "urgent_seconds": URGENT_SECONDS,
    }


def attach_budget(result: dict) -> None:
    """清除内部账户字段，目标构造中的成员待统一绑定。"""
    if result["state"] == "finished" and str(result["blocked"]).startswith("shared_"):
        result["blocked"] = None
    if result.pop("owner") is not None:
        result["budget"] = public_budget(result)
    for name in DAILY:
        del result[name], result["max_" + name]
    del result["priority"], result["blocked"]


async def _in_front(db, row, now, kind, remaining):
    """不同连接的任务可能以相反顺序拿到写锁。最后几个名额按队列顺序留给前项。"""
    if remaining >= CHECK_SLOTS or row["state"] == "pending":
        return True
    leaders = await db.execute_fetchall(
        "SELECT m.id,m.version FROM mandate_checks m "
        + ACCOUNT_JOIN
        + "LEFT JOIN mandate_usage u ON u.id=m.id AND u.version=m.version "
        "LEFT JOIN mandate_reviews r ON r.id=m.id AND r.version=m.version "
        "WHERE m.due_at<=:stamp AND m.until>:stamp AND "
        "(m.state='scheduled' OR (m.state='checking' AND m.lease_until<=:stamp)) "
        "AND (m.started_at IS NULL)=:first AND COALESCE(u.funded,0)=0 "
        "AND json_extract(r.observation,'$.status') IS NOT 'unsatisfied' "
        f"AND b.{kind}<b.max_{kind} " + QUEUE_ORDER + " LIMIT :n",
        {
            "stamp": now.isoformat(),
            "urgent": urgent_at(now),
            "first": kind == "checks",
            "n": remaining,
        },
    )
    return any((r["id"], r["version"]) == (row["id"], row["version"]) for r in leaders)


async def charge(db, row, now, kind, *, preview=False) -> str | None:
    """同时核对两级额度。失败返回具体原因，成功与状态转换一并提交。"""
    if kind not in ("checks", "rechecks", "notifications"):
        raise ValueError("Unknown mandate resource")
    key = (row["id"], row["version"])
    records = await db.execute_fetchall(
        "SELECT b.*,u.funded,u.blocked FROM mandate_budget_members a "
        "JOIN mandate_budgets b ON b.owner=a.owner "
        "LEFT JOIN mandate_usage u ON u.id=a.mandate_id AND u.version=? "
        "WHERE a.mandate_id=?",
        (row["version"], row["id"]),
    )
    if not records:
        raise ConnectorError("跟进缺少预算记录。")
    account = records[0]
    reading = kind != "notifications"
    if reading and account["funded"]:
        # 上次中断时只认领、尚未开始读取。沿用同一笔已扣额度。
        return None
    blocked = None
    shared = await shared_budget(db, now)
    capacity = DAILY[kind]
    if row["until"] > urgent_at(now):
        capacity -= RESERVED[kind]
    remaining = capacity - shared["used"][kind]
    if account[kind] >= account["max_" + kind]:
        blocked = kind
    elif remaining <= 0 or (
        reading and not await _in_front(db, row, now, kind, remaining)
    ):
        blocked = "shared_" + kind
    if blocked or preview:
        if blocked and account["blocked"] != blocked:
            await db.execute(
                "INSERT INTO mandate_usage(id,version,blocked) VALUES(?,?,?) "
                "ON CONFLICT(id,version) DO UPDATE SET blocked=excluded.blocked",
                (*key, blocked),
            )
        return blocked
    # kind 只可能取上述三种本地常量。读取与更新都在调用方写锁内。
    await db.execute(
        f"UPDATE mandate_budgets SET {kind}={kind}+1 WHERE owner=?",
        (account["owner"],),
    )
    await db.execute(
        f"INSERT INTO mandate_daily(day,{kind}) VALUES(?,1) "
        f"ON CONFLICT(day) DO UPDATE SET {kind}={kind}+1",
        (shared["day"],),
    )
    await db.execute(
        "INSERT INTO mandate_usage(id,version,funded) VALUES(?,?,?) "
        "ON CONFLICT(id,version) DO UPDATE SET blocked=NULL,funded=excluded.funded",
        (*key, int(reading)),
    )
    return None
