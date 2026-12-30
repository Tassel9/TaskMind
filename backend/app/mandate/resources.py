"""委托共用按 UTC 日结算的本机额度。所有写操作由调用方持有 BEGIN IMMEDIATE。"""

from __future__ import annotations

from datetime import datetime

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
    """在目标快照中优先呈现永久耗尽，其次呈现当前暂缓的原因。"""
    rows = await db.execute_fetchall(
        "SELECT b.*, (SELECT u.blocked FROM mandate_budget_members a "
        "JOIN mandate_checks m ON a.mandate_id=m.id "
        "JOIN mandate_usage u USING(id,version) "
        "WHERE a.owner=b.owner AND u.blocked IS NOT NULL AND "
        "(m.stop_reason='budget_exhausted' OR (m.state!='finished' AND m.until>?)) "
        "ORDER BY (m.state='finished') DESC,m.until,m.id LIMIT 1) AS blocked "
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
