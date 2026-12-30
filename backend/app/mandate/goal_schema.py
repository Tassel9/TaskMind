"""目标与单次检查一起提交。旧认领、撤权和首个满足都由原有事务裁定。"""

GOAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS mandate_goals (
    id TEXT PRIMARY KEY,
    grant_id TEXT NOT NULL,
    label TEXT NOT NULL,
    created_at TEXT NOT NULL,
    stop_reason TEXT,
    stopped_at TEXT,
    CHECK ((stopped_at IS NULL) = (stop_reason IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS mandate_active_goal
ON mandate_goals(grant_id) WHERE stop_reason IS NULL;

CREATE TABLE IF NOT EXISTS mandate_goal_members (
    goal_id TEXT NOT NULL REFERENCES mandate_goals(id),
    mandate_id TEXT PRIMARY KEY
);
CREATE INDEX IF NOT EXISTS mandate_members_by_goal ON mandate_goal_members(goal_id);

-- 同一窗口的发前复核也留痕。已失效的认领无法提交 checked_at。
CREATE TABLE IF NOT EXISTS mandate_goal_history (
    sequence INTEGER PRIMARY KEY,
    mandate_id TEXT NOT NULL REFERENCES mandate_goal_members(mandate_id),
    status TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    observed_at TEXT,
    source_at TEXT
);
CREATE TRIGGER IF NOT EXISTS mandate_goal_observed
AFTER UPDATE OF checked_at ON mandate_checks
WHEN NEW.checked_at IS NOT NULL
BEGIN
    INSERT INTO mandate_goal_history
        (mandate_id,status,checked_at,observed_at,source_at)
    SELECT mandate_id,NEW.status,NEW.checked_at,NEW.observed_at,NEW.source_at
    FROM mandate_goal_members WHERE mandate_id=NEW.id;
END;

-- 到期漏查或一次提醒只结束当前窗口。目标满足或授权不再有效则立即收口。
CREATE TRIGGER IF NOT EXISTS mandate_goal_member_finished
AFTER UPDATE OF state ON mandate_checks
WHEN NEW.state='finished' AND OLD.state!='finished'
BEGIN
    UPDATE mandate_goals SET stopped_at=NEW.stopped_at, stop_reason=CASE
        WHEN NEW.stop_reason='missed' AND EXISTS (
            SELECT 1 FROM connector_grants
            WHERE id=NEW.grant_id AND expires_at<=NEW.stopped_at
        ) THEN 'expired'
        WHEN NEW.stop_reason='dispatched' THEN 'exhausted'
        ELSE NEW.stop_reason END
    WHERE id=(SELECT goal_id FROM mandate_goal_members WHERE mandate_id=NEW.id)
        AND stop_reason IS NULL AND (
            NEW.stop_reason IN ('satisfied','revoked','expired')
            -- 提醒和复核额度独立，后续时点仍可首次检查。
            OR (NEW.stop_reason='budget_exhausted' AND EXISTS (
                SELECT 1 FROM mandate_usage u
                WHERE u.id=NEW.id AND u.version=NEW.version AND u.blocked='checks'
            ))
            OR NOT EXISTS (
                SELECT 1 FROM mandate_goal_members gm
                JOIN mandate_checks m ON m.id=gm.mandate_id
                WHERE gm.goal_id=mandate_goals.id AND m.state!='finished'
            )
        );
END;

-- 保留已派发的历史回执。未来时点不伪填查证结论，取消在途及未派发提醒。
CREATE TRIGGER IF NOT EXISTS mandate_goal_finished
AFTER UPDATE OF stop_reason ON mandate_goals
WHEN OLD.stop_reason IS NULL AND NEW.stop_reason IS NOT NULL
BEGIN
    UPDATE mandate_checks SET
        state='finished',lease=NULL,lease_until=NULL,stopped_at=NEW.stopped_at,
        stop_reason=CASE WHEN NEW.stop_reason='satisfied'
                         THEN 'goal_satisfied' ELSE NEW.stop_reason END,
        delivery=CASE WHEN delivery='pending' THEN 'cancelled' ELSE delivery END
    WHERE id IN (SELECT mandate_id FROM mandate_goal_members WHERE goal_id=NEW.id)
        AND state!='finished';
END;
"""
