"""每个版本代表一次约定。一次最多发一条，待发记录和事实判断共用一行。"""

from .goal_schema import GOAL_SCHEMA
from .resources import RESOURCE_SCHEMA

SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS mandate_checks (
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    grant_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    due_at TEXT NOT NULL,
    until TEXT NOT NULL,
    timezone TEXT NOT NULL,
    timing TEXT,
    created_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'scheduled'
        CHECK(state IN ('scheduled','checking','pending','finished')),
    started_at TEXT,
    lease TEXT,
    lease_until TEXT,
    status TEXT CHECK(status IN ('satisfied','unsatisfied','unknown')),
    reason TEXT,
    observed_at TEXT,
    source_at TEXT,
    checked_at TEXT,
    notification_id TEXT UNIQUE,
    delivery TEXT NOT NULL DEFAULT 'none'
        CHECK(delivery IN ('none','pending','unknown','acknowledged','cancelled')),
    dispatched_at TEXT,
    acknowledged_at TEXT,
    stop_reason TEXT,
    stopped_at TEXT,
    PRIMARY KEY (id,version),
    CHECK ((state='finished') = (stop_reason IS NOT NULL)),
    CHECK ((state='checking') = (lease IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS mandate_one_due
ON mandate_checks(grant_id,due_at)
WHERE state!='finished' OR stop_reason='dispatched';
CREATE INDEX IF NOT EXISTS mandate_by_state ON mandate_checks(state,due_at);

-- 授权 ID 是单账号、单对象的不可复用引用。只保留引用和判断，不复制路径或信件。
-- 撤权、断开、授权过期均在连接器事务内停止未交付的工作。
CREATE TRIGGER IF NOT EXISTS mandate_revoke AFTER DELETE ON connector_grants
BEGIN
    UPDATE mandate_checks SET
        state='finished', lease=NULL, lease_until=NULL,
        stop_reason=CASE WHEN julianday(OLD.expires_at)<=julianday('now')
                         THEN 'expired' ELSE 'revoked' END,
        stopped_at=max(strftime('%Y-%m-%dT%H:%M:%f+00:00','now'),
                       coalesce(checked_at,started_at,created_at)),
        delivery=CASE WHEN delivery='pending' THEN 'cancelled' ELSE delivery END
    WHERE grant_id=OLD.id AND state!='finished';
END;

CREATE TABLE IF NOT EXISTS mandate_events (
    grant_id TEXT NOT NULL REFERENCES connector_grants(id) ON DELETE CASCADE,
    event_id TEXT NOT NULL,
    object_version INTEGER NOT NULL,
    PRIMARY KEY(grant_id,event_id)
);
CREATE INDEX IF NOT EXISTS mandate_event_version
ON mandate_events(grant_id,object_version);

-- 交付复核没有 connector_grants 权限，旧客户端无法将其当成非空检查。
-- 每一版的授权只在对应检查的时窗和状态内有效。仅存宿主冻结的引用。
CREATE TABLE IF NOT EXISTS mandate_reviews (
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    observation TEXT,
    PRIMARY KEY(id,version),
    FOREIGN KEY(id,version) REFERENCES mandate_checks(id,version) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS mandate_review_task ON mandate_reviews(task_id);

CREATE TABLE IF NOT EXISTS mandate_activity (
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    first_pending_at TEXT,
    channel TEXT CHECK(channel IN ('foreground','system')),
    opened_at TEXT,
    handled_at TEXT,
    observations INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(id,version),
    FOREIGN KEY(id,version) REFERENCES mandate_checks(id,version) ON DELETE CASCADE
);
"""
    + RESOURCE_SCHEMA
    + GOAL_SCHEMA
)
