"""Share committed transcript prefixes with Trace. The current turn stays inline."""

from __future__ import annotations

import json

import aiosqlite
from pydantic import TypeAdapter

from app.agent.events import AgentEvent
from app.conversation.store import Transcript
from app.models.types import Message

_MESSAGES = TypeAdapter(list[Message])

# A generation starts at sequence zero. Its AUTOINCREMENT IDs are immutable,
# but can be interleaved with IDs from other conversations. On a rewrite keep
# each referenced row once, and reclaim the unused suffix on trace deletion.
SCHEMA = """
CREATE TABLE IF NOT EXISTS trace_prefixes (
    event_id TEXT PRIMARY KEY REFERENCES agent_events(event_id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL,
    first_id INTEGER NOT NULL,
    last_id INTEGER NOT NULL,
    message_count INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trace_range
ON trace_prefixes(conversation_id, last_id);
CREATE INDEX IF NOT EXISTS idx_trace_generation
ON trace_prefixes(first_id, last_id);

CREATE TABLE IF NOT EXISTS trace_archive (
    id INTEGER PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    name TEXT,
    tool_call_id TEXT,
    tool_calls_json TEXT NOT NULL,
    reasoning TEXT
);
CREATE INDEX IF NOT EXISTS idx_trace_archive ON trace_archive(conversation_id, id);

CREATE TRIGGER IF NOT EXISTS trace_release AFTER DELETE ON trace_prefixes
BEGIN
    DELETE FROM trace_archive
    WHERE conversation_id=OLD.conversation_id
      AND id BETWEEN OLD.first_id AND OLD.last_id
      AND id > COALESCE((SELECT MAX(last_id) FROM trace_prefixes
                         WHERE first_id=OLD.first_id), 0);
END;
"""

# The trace store can be initialized without the conversation store. Install
# this trigger in the same transaction as the first reference, once messages
# exists. This also covers direct conversation deletion and older writers.
_ARCHIVE = """
CREATE TRIGGER IF NOT EXISTS trace_preserve BEFORE DELETE ON messages
WHEN EXISTS (SELECT 1 FROM trace_prefixes
             WHERE conversation_id=OLD.conversation_id
               AND last_id>=OLD.id AND first_id<=OLD.id)
BEGIN
    INSERT INTO trace_archive VALUES (
        OLD.id, OLD.conversation_id, OLD.role, OLD.content, OLD.name,
        OLD.tool_call_id, OLD.tool_calls_json, OLD.reasoning
    );
END
"""


async def split_event(
    db: aiosqlite.Connection, event: AgentEvent, base: Transcript,
) -> tuple[AgentEvent, tuple | None]:
    result = event.result
    count = len(base.messages)
    # Compare the public, redacted event with exactly the committed prefix.
    # Never reference raw process data in place of a redacted message.
    if (not count or result is None or event.conversation_id != base.conversation_id
            or result.messages[:count] != base.messages):
        return event, None
    # The caller already holds the writer lock. A rewrite or stale snapshot
    # must fall back to a self-contained event, even at an identical length.
    rows = await db.execute_fetchall(
        """SELECT id FROM messages WHERE conversation_id=? AND sequence=0
           AND EXISTS (SELECT 1 FROM messages
                       WHERE id=? AND conversation_id=? AND sequence=?)""",
        (base.conversation_id, base.revision, base.conversation_id, count - 1),
    )
    if not rows:
        return event, None
    await db.execute(_ARCHIVE)
    tail = result.model_copy(update={"messages": result.messages[count:]})
    return event.model_copy(update={"result": tail}), (
        event.event_id, base.conversation_id, rows[0][0], int(base.revision), count,
    )


async def read_prefix(db: aiosqlite.Connection, row: aiosqlite.Row) -> str:
    """Fetch a single ordered JSON array in the same snapshot as its event.

    Aggregate in the SQLite worker, avoiding one Python Row, JSON decode and
    model construction per message on the event loop. IDs never move between
    generations. A referenced range is either entirely live or archived.
    """
    bounds = (row["conversation_id"], row["first_id"], row["last_id"])
    for table in ("messages", "trace_archive"):
        (batch,) = await db.execute_fetchall(
            f"""SELECT COUNT(*), json_group_array(json_object(
                    'role', role, 'content', content, 'name', name,
                    'tool_call_id', tool_call_id, 'tool_calls', json(tool_calls_json),
                    'reasoning', reasoning
                )) FROM (
                    SELECT role, content, name, tool_call_id, tool_calls_json, reasoning
                    FROM {table}
                    WHERE conversation_id=? AND id BETWEEN ? AND ?
                    ORDER BY id
                )""",
            bounds,
        )
        if batch[0] == row["message_count"]:
            return batch[1]
    raise ValueError("Trace 历史记录不完整")


def restore_event(
    row: aiosqlite.Row, prefix: tuple[str, str] | None,
) -> AgentEvent:
    if prefix is None:
        return AgentEvent.model_validate_json(row["payload_json"])
    data = json.loads(row["payload_json"])
    cid, messages = prefix
    if data["conversation_id"] != cid:
        raise ValueError("Trace 会话与历史引用不一致")
    data["result"]["messages"][:0] = _MESSAGES.validate_json(messages)
    # Revalidate and redact the assembled result exactly like an inline event.
    return AgentEvent.model_validate(data)
