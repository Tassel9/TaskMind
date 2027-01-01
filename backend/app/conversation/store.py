"""基于 SQLite 的本地会话存储。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import aiosqlite

from app.models.types import Message, MessageRole, ToolCall
from app.paths import BACKEND_HOME

from .inputs import InboxItem
from .message_batch import MESSAGE_BATCH, decode_messages
from .models import Conversation, ConversationMessageRecord

DEFAULT_DATABASE_PATH = (
    BACKEND_HOME / ".taskmind" / "taskmind.db"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    name TEXT,
    tool_call_id TEXT,
    tool_calls_json TEXT NOT NULL DEFAULT '[]',
    reasoning TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(conversation_id, sequence),
    FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation_sequence
ON messages(conversation_id, sequence);

CREATE INDEX IF NOT EXISTS idx_conversations_updated_at
ON conversations(updated_at DESC);

-- Acknowledged input survives a reconnect. After removal or transcript commit
-- keep only an idempotency receipt, never a second copy of the user's text.
CREATE TABLE IF NOT EXISTS conversation_inbox (
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    digest BLOB NOT NULL,
    payload TEXT,
    steering INTEGER NOT NULL,
    position INTEGER NOT NULL,
    claimed_run TEXT,
    PRIMARY KEY(conversation_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_conversation_inbox_pending
ON conversation_inbox(conversation_id, position) WHERE payload IS NOT NULL;

-- No text copies. Only the last verified result may be referenced as feedback.
CREATE TABLE IF NOT EXISTS preference_turns (
    owner TEXT NOT NULL,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    input_id TEXT NOT NULL,
    result_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    influenced INTEGER NOT NULL,
    visible INTEGER NOT NULL,
    PRIMARY KEY(owner, input_id)
);
CREATE INDEX IF NOT EXISTS idx_preference_turn
ON preference_turns(conversation_id,visible);
"""


class ConversationChanged(ValueError):
    """A different writer committed after this transcript was read."""


@dataclass(frozen=True)
class Transcript:
    conversation_id: str
    messages: tuple[Message, ...]
    revision: str
    database_path: Path


async def _revision(db: aiosqlite.Connection, cid: str) -> str:
    # Messages are append-only or replaced together. AUTOINCREMENT allocates
    # a fresh tail id even for a rewrite of the same length. Empty has no tail.
    row = await (await db.execute(
        "SELECT id FROM messages WHERE conversation_id=? "
        "ORDER BY sequence DESC LIMIT 1", (cid,),
    )).fetchone()
    return str(row[0]) if row else "0"


async def _feedback(db, cid: str, owner: str | None) -> dict | None:
    if not owner:
        return None
    row = await (await db.execute(
        "SELECT result_id, usage_refs FROM preference_turns "
        "WHERE owner=? AND conversation_id=? AND visible=1", (owner, cid),
    )).fetchone()
    return dict(row) if row else None


class SQLiteConversationStore:
    """将会话与通用消息保存在单个 SQLite 文件中。"""

    def __init__(self, database_path: str | Path = DEFAULT_DATABASE_PATH) -> None:
        self.database_path = Path(database_path).expanduser().resolve()

    async def initialize(self) -> None:
        """创建数据库目录和数据表（含幂等列迁移）。"""

        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as database:
            await database.executescript(_SCHEMA)
            await _ensure_column(database, "messages", "reasoning", "TEXT")
            await _ensure_column(database, "conversation_inbox", "claimed_run", "TEXT")
            await _ensure_column(database, "preference_turns", "usage_refs", "TEXT")
            await database.commit()

    async def create(
        self,
        *,
        title: str = "新会话",
        messages: Sequence[Message] = (),
    ) -> Conversation:
        """创建会话，并可同时写入初始消息。"""

        normalized_title = _normalize_title(title)
        conversation_id = uuid4().hex
        now = _now_iso()
        async with self._connect() as database:
            await database.execute(
                """
                INSERT INTO conversations (id, title, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (conversation_id, normalized_title, now, now),
            )
            await self._insert_messages(database, conversation_id, messages, now)
            await database.commit()

        conversation = await self.get(conversation_id)
        if conversation is None:  # pragma: no cover - SQLite 写入后的防御性检查
            raise RuntimeError("创建会话后无法重新读取会话")
        return conversation

    async def get(self, conversation_id: str) -> Conversation | None:
        """按完整 ID 获取会话。"""

        async with self._connect() as database:
            cursor = await database.execute(
                _BY_ID,
                (conversation_id,),
            )
            row = await cursor.fetchone()
        return _conversation_from_row(row) if row is not None else None

    async def resolve(self, identifier: str) -> Conversation | None:
        """使用完整 ID 或唯一 ID 前缀查找会话。"""

        normalized = identifier.strip()
        if not normalized:
            return None

        exact = await self.get(normalized)
        if exact is not None:
            return exact

        async with self._connect() as database:
            cursor = await database.execute(
                _CONVERSATION_SELECT
                + " WHERE c.id LIKE ? GROUP BY c.id ORDER BY c.updated_at DESC LIMIT 2",
                (f"{normalized}%",),
            )
            rows = await cursor.fetchall()
        if len(rows) > 1:
            raise ValueError(f"会话 ID 前缀不唯一：{identifier}")
        return _conversation_from_row(rows[0]) if rows else None

    async def latest(self) -> Conversation | None:
        """返回最近更新的会话。"""

        conversations = await self.list(limit=1)
        return conversations[0] if conversations else None

    async def list(self, *, limit: int = 20) -> tuple[Conversation, ...]:
        """按最近更新时间倒序列出会话。"""

        if limit < 1:
            raise ValueError("limit must be at least 1")
        async with self._connect() as database:
            cursor = await database.execute(
                _CONVERSATION_SELECT
                + " GROUP BY c.id ORDER BY c.updated_at DESC LIMIT ?",
                (limit,),
            )
            rows = await cursor.fetchall()
        return tuple(_conversation_from_row(row) for row in rows)

    async def load_messages(self, conversation_id: str) -> tuple[Message, ...]:
        """按原始顺序读取会话中的全部消息。"""

        messages, _ = await self.load_with_reply(conversation_id)
        return messages

    async def load_with_reply(
        self, conversation_id: str, owner: str | None = None,
    ) -> tuple[tuple[Message, ...], dict | None]:
        """Take transcript and its feedback anchor from one SQLite snapshot."""
        state, receipt = await self._transcript(conversation_id, owner)
        return state.messages, receipt

    async def snapshot(self, conversation_id: str) -> Transcript:
        state, _ = await self._transcript(conversation_id, None)
        return state

    async def _transcript(
        self, conversation_id: str, owner: str | None,
    ) -> tuple[Transcript, dict | None]:
        async with self._connect() as database:
            await database.execute("BEGIN")
            exists = await database.execute(
                "SELECT 1 FROM conversations WHERE id=?", (conversation_id,),
            )
            if await exists.fetchone() is None:
                raise KeyError(f"会话不存在：{conversation_id}")
            revision = await _revision(database, conversation_id)
            receipt = await _feedback(database, conversation_id, owner)
            # The worker aggregates in sequence order in this same snapshot.
            # Release the read transaction before constructing Python models.
            (batch,) = await database.execute_fetchall(
                f"""SELECT {MESSAGE_BATCH} FROM (
                    SELECT role, content, name, tool_call_id, tool_calls_json, reasoning
                    FROM messages WHERE conversation_id=? ORDER BY sequence
                )""",
                (conversation_id,),
            )
        messages = decode_messages(batch[0])
        state = Transcript(conversation_id, messages, revision, self.database_path)
        return state, receipt

    async def display_page(
        self, cid: str, *, size: int, before: int | None = None,
        revision: str | None = None, owner: str | None = None,
    ) -> tuple[Conversation, tuple[Message, ...], dict, dict | None]:
        """Read visible chat rows, cursor and feedback from one snapshot."""
        if not 1 <= size <= 128:
            raise ValueError("invalid page size")
        async with self._connect() as db:
            await db.execute("BEGIN")
            meta = await (await db.execute(_BY_ID, (cid,))).fetchone()
            if meta is None:
                raise KeyError(cid)
            current = await _revision(db, cid)
            if revision is not None and current != revision:
                raise ConversationChanged("会话已更新，请重新加载。")
            receipt = await _feedback(db, cid, owner) if before is None else None
            rows = await db.execute_fetchall(
                """SELECT sequence,role,content,name,tool_call_id,tool_calls_json,
                          NULL AS reasoning FROM messages
                   WHERE conversation_id=? AND sequence < ?
                     AND (role='user' OR (role='assistant' AND content<>''
                          AND tool_calls_json='[]'))
                   ORDER BY sequence DESC LIMIT ?""",
                (cid, before if before is not None else 2**63 - 1, size + 1),
            )
            more = len(rows) > size
            page = list(reversed(rows[:size]))
            # Prefer a user boundary. A single very long answer may span pages.
            if more:
                start = next((i for i, r in enumerate(page) if r["role"] == "user"), 0)
                page = page[start:]
            marker = None
            if page and page[0]["role"] == "assistant":
                previous = await (await db.execute(
                    "SELECT name FROM messages WHERE conversation_id=? "
                    "AND sequence<? AND role='user' ORDER BY sequence DESC LIMIT 1",
                    (cid, page[0]["sequence"]),
                )).fetchone()
                if previous and (previous[0] or "").startswith("taskmind_profile_"):
                    marker = previous[0]
        info = {
            "revision": current,
            "before": page[0]["sequence"] if more else None,
            "sequences": [r["sequence"] for r in page],
            "initial_profile": marker,
        }
        messages = tuple(_message_from_row(row) for row in page)
        return _conversation_from_row(meta), messages, info, receipt

    async def search_messages(
        self,
        conversation_id: str,
        query: str,
        *,
        limit: int = 10,
    ) -> tuple[ConversationMessageRecord, ...]:
        """在当前会话的原始消息中检索，不读取压缩后的模型请求视图。"""

        normalized = query.strip()
        if not normalized:
            raise ValueError("query must be a non-empty string")
        if limit < 1 or limit > 20:
            raise ValueError("limit must be between 1 and 20")
        if await self.get(conversation_id) is None:
            raise KeyError(f"会话不存在：{conversation_id}")
        async with self._connect() as database:
            cursor = await database.execute(
                """
                SELECT sequence, role, content, name, tool_call_id,
                       tool_calls_json, reasoning, created_at
                FROM messages
                WHERE conversation_id = ?
                  AND instr(lower(coalesce(content, '')), lower(?)) > 0
                ORDER BY sequence DESC LIMIT ?
                """,
                (conversation_id, normalized, limit),
            )
            rows = await cursor.fetchall()
        return tuple(_message_record_from_row(row) for row in rows)

    async def load_message_window(
        self,
        conversation_id: str,
        sequence: int,
        *,
        before: int = 2,
        after: int = 2,
    ) -> tuple[ConversationMessageRecord, ...]:
        """按会话内序号读取一段原始消息窗口。"""

        if sequence < 0:
            raise ValueError("sequence cannot be negative")
        if before < 0 or after < 0 or before > 10 or after > 10:
            raise ValueError("before and after must be between 0 and 10")
        if await self.get(conversation_id) is None:
            raise KeyError(f"会话不存在：{conversation_id}")
        async with self._connect() as database:
            cursor = await database.execute(
                """
                SELECT sequence, role, content, name, tool_call_id,
                       tool_calls_json, reasoning, created_at
                FROM messages
                WHERE conversation_id = ? AND sequence BETWEEN ? AND ?
                ORDER BY sequence ASC
                """,
                (conversation_id, max(0, sequence - before), sequence + after),
            )
            rows = await cursor.fetchall()
        return tuple(_message_record_from_row(row) for row in rows)

    async def preference_turn(
        self, conversation_id: str, owner: str, *, input_id: str | None = None,
    ) -> dict | None:
        async with self._connect() as database:
            cursor = await database.execute(
                "SELECT * FROM preference_turns WHERE owner=? AND " +
                ("input_id=?" if input_id else "conversation_id=? AND visible=1"),
                (owner, input_id or conversation_id),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def preference_lineage(self, owner: str, result_id: str) -> bytes | None:
        """Return an opaque work relation. This never grants reply permission."""
        async with self._connect() as database:
            exists = await database.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='preference_lineage'"
            )
            if await exists.fetchone() is None:
                return None
            cursor = await database.execute(
                "SELECT protected FROM preference_lineage "
                "WHERE owner=? AND result_id=?",
                (owner, result_id),
            )
            row = await cursor.fetchone()
            return bytes(row[0]) if row else None

    async def pending_inputs(self, cid: str) -> list[tuple[bool, InboxItem]]:
        async with self._connect() as db:
            rows = await db.execute_fetchall(
                "SELECT steering,payload FROM conversation_inbox "
                "WHERE conversation_id=? AND payload IS NOT NULL "
                "AND claimed_run IS NULL ORDER BY position",
                (cid,),
            )
        return [
            (bool(row[0]), InboxItem.model_validate_json(row[1])) for row in rows
        ]

    async def claim_inputs(
        self, cid: str, run_id: str, items: list[InboxItem], *, offset: int,
    ) -> None:
        # Bind before model/tool dispatch. A crash cannot expose the same
        # input both as a recoverable Run and as pending work.
        async with self._connect() as db:
            cursor = await db.executemany(
                "UPDATE conversation_inbox SET claimed_run=?,position=? "
                "WHERE conversation_id=? AND item_id=? AND claimed_run IS NULL "
                "AND payload IS NOT NULL",
                [(run_id, i, cid, x.id) for i, x in enumerate(items, offset)],
            )
            if cursor.rowcount != len(items):
                raise ValueError("消息已被接收，请刷新会话。")
            await db.commit()

    async def reconcile_inputs(self) -> None:
        """After exclusive startup reconciliation, retain orphaned inputs once."""
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            runs = await db.execute_fetchall(
                "SELECT DISTINCT i.conversation_id,i.claimed_run,r.user_message "
                "FROM conversation_inbox i JOIN runs r ON r.run_id=i.claimed_run "
                "AND r.conversation_id=i.conversation_id WHERE i.payload IS NOT NULL "
                "AND r.status NOT IN ('running','pending') ORDER BY r.created_at"
            )
            for cid, rid, opening in runs:
                rows = await db.execute_fetchall(
                    "SELECT position,payload FROM conversation_inbox "
                    "WHERE conversation_id=? AND claimed_run=? ORDER BY position",
                    (cid, rid),
                )
                messages = [InboxItem.model_validate_json(r[1]).message() for r in rows]
                if rows[0][0] > 0:  # Ordinary opening prompt was not queued.
                    messages.insert(0, Message(role=MessageRole.USER, content=opening))
                messages.append(Message(
                    role=MessageRole.ASSISTANT,
                    content="上次运行在保存对话前中断。已保留输入，请在执行详情核对结果。",
                ))
                offset = await db.execute_fetchall(
                    "SELECT coalesce(max(sequence),-1)+1 FROM messages "
                    "WHERE conversation_id=?", (cid,),
                )
                now = _now_iso()
                await self._insert_messages(db, cid, messages, now, offset[0][0])
                await db.execute(
                    "UPDATE preference_turns SET visible=0,usage_refs=NULL "
                    "WHERE conversation_id=? AND visible=1", (cid,),
                )
                await db.execute(
                    "UPDATE conversations SET updated_at=? WHERE id=?", (now, cid),
                )
                await db.execute(
                    "UPDATE conversation_inbox SET payload=NULL,claimed_run=NULL "
                    "WHERE conversation_id=? AND claimed_run=?", (cid, rid),
                )
            await db.commit()

    async def enqueue_input(self, cid: str, item: InboxItem, steer: bool) -> bool:
        payload = item.model_dump_json()
        digest = hashlib.sha256(payload.encode()).digest()
        async with self._connect() as db:
            cursor = await db.execute(
                "INSERT INTO conversation_inbox "
                "(conversation_id,item_id,digest,payload,steering,position) "
                "VALUES(?,?,?,?,?,(SELECT coalesce(max(position),0)+1 "
                "FROM conversation_inbox WHERE conversation_id=? "
                "AND payload IS NOT NULL)) "
                "ON CONFLICT(conversation_id,item_id) DO NOTHING",
                (cid, item.id, digest, payload, steer, cid),
            )
            if cursor.rowcount == 0:
                rows = await db.execute_fetchall(
                    "SELECT digest FROM conversation_inbox "
                    "WHERE conversation_id=? AND item_id=?", (cid, item.id),
                )
                if rows[0][0] != digest:
                    raise ValueError("消息标识已用于另一条输入。")
                return False
            await db.commit()
            return True

    async def update_inputs(
        self, cid: str, items: list[InboxItem], action: str,
    ) -> None:
        async with self._connect() as db:
            for item in items:
                if action == "steer":
                    # Promotion appends after all earlier steers, regardless
                    # of the original order in the follow-up queue.
                    cursor = await db.execute(
                        "UPDATE conversation_inbox SET steering=1, position="
                        "(SELECT max(position)+1 FROM conversation_inbox "
                        "WHERE conversation_id=? AND payload IS NOT NULL) "
                        "WHERE conversation_id=? AND item_id=? "
                        "AND payload IS NOT NULL AND steering=0 "
                        "AND claimed_run IS NULL",
                        (cid, cid, item.id),
                    )
                else:
                    cursor = await db.execute(
                        "UPDATE conversation_inbox SET payload=? "
                        "WHERE conversation_id=? AND item_id=? AND payload IS NOT NULL "
                        "AND claimed_run IS NULL",
                        (None if action == "remove" else item.model_dump_json(),
                         cid, item.id),
                    )
                if not cursor.rowcount:
                    raise ValueError("这条消息已处理，请刷新队列。")
            await db.commit()

    async def replace_messages(
        self,
        conversation_id: str,
        messages: Sequence[Message],
        *,
        preference_turn: dict | None = None,
        input_ids: tuple[str, ...] = (),
        base: Transcript | None = None,
    ) -> Conversation:
        """Commit the transcript and receipts together, appending stable prefixes."""
        offset = 0
        append = False
        if base is not None:
            if base.conversation_id != conversation_id:
                raise ValueError("会话快照不匹配")
            count = len(base.messages)
            if len(messages) >= count and tuple(messages[:count]) == base.messages:
                offset = count
                append = True

        now = _now_iso()
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            cursor = await database.execute(
                "SELECT 1 FROM conversations WHERE id = ?",
                (conversation_id,),
            )
            if await cursor.fetchone() is None:
                raise KeyError(f"会话不存在：{conversation_id}")
            if base is not None:
                if await _revision(database, conversation_id) != base.revision:
                    raise ConversationChanged("会话已更新，未覆盖新消息，请刷新核对。")
            if not append:
                await database.execute(
                    "DELETE FROM messages WHERE conversation_id = ?",
                    (conversation_id,),
                )
            await self._insert_messages(
                database, conversation_id, messages[offset:], now, offset,
            )
            if input_ids:
                await database.executemany(
                    "UPDATE conversation_inbox SET payload=NULL,claimed_run=NULL "
                    "WHERE conversation_id=? AND item_id=?",
                    [(conversation_id, key) for key in input_ids],
                )
            await database.execute(
                "UPDATE preference_turns SET visible=0, usage_refs=NULL "
                "WHERE conversation_id=? AND visible=1",
                (conversation_id,),
            )
            if preference_turn is not None:
                protected = preference_turn.get("lineage")
                conflict = (
                    " ON CONFLICT(owner,input_id) DO NOTHING" if protected else ""
                )
                inserted = await database.execute(
                    """INSERT INTO preference_turns
                       (owner,conversation_id,input_id,result_id,task_id,
                        influenced,visible,usage_refs)
                       VALUES (:owner,:conversation_id,:input_id,:result_id,
                               :task_id,:influenced,:visible,:usage_refs)""" + conflict,
                    {"usage_refs": None, **preference_turn,
                     "conversation_id": conversation_id},
                )
                if protected:
                    if inserted.rowcount == 0:
                        # Another process won the input. Roll back the message
                        # replacement and visibility changes in this transaction.
                        from app.memory.preferences.service import DuplicateInput

                        await database.rollback()
                        raise DuplicateInput
                    # No schema change on the default path. Save evidence links
                    # atomically with the result, separately from ordinal access.
                    await database.execute(
                        """CREATE TABLE IF NOT EXISTS preference_lineage (
                            owner TEXT NOT NULL,
                            input_id TEXT NOT NULL,
                            result_id TEXT NOT NULL,
                            protected BLOB NOT NULL,
                            PRIMARY KEY (owner, result_id),
                            FOREIGN KEY (owner,input_id)
                              REFERENCES preference_turns(owner,input_id)
                              ON DELETE CASCADE
                        ) WITHOUT ROWID"""
                    )
                    await database.execute(
                        "INSERT INTO preference_lineage VALUES(?,?,?,?)",
                        (preference_turn["owner"], preference_turn["input_id"],
                         preference_turn["result_id"], protected),
                    )
            await database.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (now, conversation_id),
            )
            await database.commit()

        conversation = await self.get(conversation_id)
        if conversation is None:  # pragma: no cover - SQLite 更新后的防御性检查
            raise RuntimeError("更新会话后无法重新读取会话")
        return conversation

    async def rename(self, conversation_id: str, title: str) -> Conversation:
        """修改会话标题。"""

        now = _now_iso()
        async with self._connect() as database:
            cursor = await database.execute(
                """
                UPDATE conversations
                SET title = ?, updated_at = ?
                WHERE id = ?
                """,
                (_normalize_title(title), now, conversation_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(f"会话不存在：{conversation_id}")
            await database.commit()

        conversation = await self.get(conversation_id)
        if conversation is None:  # pragma: no cover - SQLite 更新后的防御性检查
            raise RuntimeError("重命名会话后无法重新读取会话")
        return conversation

    async def delete(self, conversation_id: str) -> bool:
        """删除会话及其消息，并返回是否实际删除。"""

        async with self._connect() as database:
            cursor = await database.execute(
                "DELETE FROM conversations WHERE id = ?",
                (conversation_id,),
            )
            await database.commit()
        return cursor.rowcount > 0

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        database = await aiosqlite.connect(self.database_path)
        database.row_factory = aiosqlite.Row
        await database.execute("PRAGMA foreign_keys = ON")
        try:
            yield database
        finally:
            await database.close()

    @staticmethod
    async def _insert_messages(
        database: aiosqlite.Connection,
        conversation_id: str,
        messages: Sequence[Message],
        created_at: str,
        offset: int = 0,
    ) -> None:
        rows = [
            (
                conversation_id,
                sequence,
                message.role.value,
                message.content,
                message.name,
                message.tool_call_id,
                json.dumps(
                    [
                        tool_call.model_dump(mode="json")
                        for tool_call in message.tool_calls
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                message.reasoning,
                created_at,
            )
            for sequence, message in enumerate(messages, offset)
        ]
        if rows:
            await database.executemany(
                """
                INSERT INTO messages (
                    conversation_id,
                    sequence,
                    role,
                    content,
                    name,
                    tool_call_id,
                    tool_calls_json,
                    reasoning,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )


# Count with a covering index without grouping the joined message bodies.
_BY_ID = """
SELECT c.id, c.title, c.created_at, c.updated_at,
       (SELECT COUNT(*) FROM messages WHERE conversation_id=c.id) AS message_count
FROM conversations AS c WHERE c.id=?
"""


_CONVERSATION_SELECT = """
SELECT
    c.id,
    c.title,
    c.created_at,
    c.updated_at,
    COUNT(m.id) AS message_count
FROM conversations AS c
LEFT JOIN messages AS m ON m.conversation_id = c.id
"""


def _conversation_from_row(row: aiosqlite.Row) -> Conversation:
    return Conversation(
        id=row["id"],
        title=row["title"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
        message_count=row["message_count"],
    )


async def _ensure_column(
    database: aiosqlite.Connection,
    table: str,
    column: str,
    definition: str,
) -> None:
    """幂等迁移：表中缺少指定列时追加（用于旧数据库升级）。"""

    cursor = await database.execute(f"PRAGMA table_info({table})")
    columns = {row["name"] for row in await cursor.fetchall()}
    if column not in columns:
        await database.execute(
            f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
        )


def _message_from_row(row: aiosqlite.Row) -> Message:
    raw_tool_calls = json.loads(row["tool_calls_json"])
    return Message(
        role=row["role"],
        content=row["content"],
        name=row["name"],
        tool_call_id=row["tool_call_id"],
        tool_calls=tuple(ToolCall.model_validate(item) for item in raw_tool_calls),
        reasoning=row["reasoning"],
    )


def _message_record_from_row(row: aiosqlite.Row) -> ConversationMessageRecord:
    return ConversationMessageRecord(
        sequence=row["sequence"],
        message=_message_from_row(row),
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def _normalize_title(title: str) -> str:
    normalized = " ".join(title.split()).strip()
    return normalized[:80] or "新会话"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()
