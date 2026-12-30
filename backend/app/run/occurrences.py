"""调度器和 Run 共用的在途时点。成功回写计划后由 Run 保存历史。"""

from contextvars import ContextVar

import aiosqlite

# 仅在调度器调用 dispatch 的作用域内传递，不暴露给模型或外部接口。
current_claim: ContextVar[str | None] = ContextVar("automation_claim", default=None)


class OccurrenceRevoked(RuntimeError):
    """用户在排队期间取消、暂停或替换了认领。"""


SCHEMA = """
CREATE TABLE IF NOT EXISTS automation_claims (
    automation_id TEXT NOT NULL,
    scheduled_for TEXT NOT NULL,
    claim_id TEXT,
    entered INTEGER NOT NULL DEFAULT 0,
    run_id TEXT UNIQUE,
    PRIMARY KEY (automation_id, scheduled_for)
);
"""


async def reserved_run(
    db: aiosqlite.Connection, automation_id: str, scheduled_for: str
) -> str | None:
    """在创建 Run 的同一写事务中核验计划，找回尚未执行的那条 Run。"""

    key = automation_id, scheduled_for
    claims = await db.execute_fetchall(
        "SELECT run_id, claim_id FROM automation_claims "
        "WHERE automation_id = ? AND scheduled_for = ?",
        key,
    )
    token = current_claim.get()
    managed = token is not None or bool(claims)
    # 无本地计划的独立 ConversationService 仍可保存外部触发来源。
    if not managed and await db.execute_fetchall(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'automations'"
    ):
        managed = bool(
            await db.execute_fetchall(
                "SELECT 1 FROM automations WHERE id = ?", (automation_id,)
            )
        )
    if managed:
        if not token or not claims or claims[0]["claim_id"] != token:
            raise OccurrenceRevoked("automation claim changed")
        valid = await db.execute_fetchall(
            "SELECT 1 FROM automations "
            "WHERE id = ? AND next_run_at = ? AND status = 'active'",
            key,
        )
        if not valid:
            raise OccurrenceRevoked("automation no longer active at scheduled time")
    rows = await db.execute_fetchall(
        "SELECT run_id, status FROM runs "
        "WHERE source = 'automation' AND source_id = ? AND scheduled_for = ?",
        key,
    )
    if not rows:
        return None
    if (
        len(rows) == 1
        and claims
        and rows[0]["status"] == "pending"
        and rows[0]["run_id"] == claims[0]["run_id"]
    ):
        return rows[0]["run_id"]
    raise ValueError("automation occurrence already has a run")
