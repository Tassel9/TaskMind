"""Ordered message batches shared by conversation snapshots and trace replay."""

from pydantic import TypeAdapter

from app.models.types import Message

# Use in an aggregate over an ordered subquery. Keep common text rows small,
# and embed the stored tool array as JSON rather than a double-encoded string.
# Return UTF-8 bytes so Python need not decode the entire array to str first.
MESSAGE_BATCH = """
CAST(json_group_array(
    CASE WHEN name IS NULL AND tool_call_id IS NULL
              AND tool_calls_json='[]' AND reasoning IS NULL
         THEN json_object('role', role, 'content', content)
         ELSE json_object(
             'role', role, 'content', content, 'name', name,
             'tool_call_id', tool_call_id, 'tool_calls', json(tool_calls_json),
             'reasoning', reasoning
         )
    END
) AS BLOB)
"""

_MESSAGES = TypeAdapter(tuple[Message, ...])


def decode_messages(payload: bytes) -> tuple[Message, ...]:
    """Validate all messages, including nested tool calls, in one pass."""
    return _MESSAGES.validate_json(payload)
