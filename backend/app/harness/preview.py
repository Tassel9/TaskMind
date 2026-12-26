"""Select one explicitly requested record within an existing read_file preview."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from app.models.types import Message, MessageRole, ToolResult

_ID = re.compile(
    r"(?<![a-zA-Z0-9_-])[a-zA-Z][a-zA-Z0-9]{0,23}[-_][a-zA-Z0-9]{2,32}"
    r"(?![a-zA-Z0-9_-])"
)


def preserve_row(
    original: Sequence[Message],
    projected: tuple[Message, ...],
    query: str,
    estimate: Callable[[tuple[Message, ...]], int],
    head: int,
    tail: int,
) -> tuple[Message, ...] | None:
    """Keep one exact row in place of part of the head/tail. Never retrieve data."""
    keys = {k for k in _ID.findall(query or "") if any(c.isdigit() for c in k)}
    if len(keys) != 1:
        return None
    key = keys.pop()
    found = None
    for message in original:
        if message.role != MessageRole.TOOL or message.name != "read_file":
            continue
        if key not in (message.content or ""):
            continue
        try:
            result = ToolResult.model_validate_json(message.content or "", strict=True)
        except ValueError:
            return None
        if (
            not result.success
            or result.error
            or result.output_truncated
            or result.evidence_error
            or result.tool_call_id != message.tool_call_id
            or result.tool_name != "read_file"
            or not result.output
        ):
            return None
        for match in _ID.finditer(result.output):
            if match.group() == key:
                if found is not None:
                    return None
                found = result, match.start()
    if found is None:
        return None
    result, at = found
    source = result.output or ""
    start = source.rfind("\n", 0, at) + 1
    end = source.find("\n", at)
    if end < 0 or end - start > 512 or start < head or end > len(source) - tail:
        return None
    matches = [
        (i, m)
        for i, m in enumerate(projected)
        if m.role == MessageRole.TOOL and m.tool_call_id == result.tool_call_id
    ]
    if (
        len(matches) != 1
        or sum(
            m.role == MessageRole.TOOL and m.tool_call_id == result.tool_call_id
            for m in original
        )
        != 1
    ):
        return None
    index, old = matches[0]
    calls = [
        call.name
        for m in original
        for call in m.tool_calls
        if call.id == result.tool_call_id
    ]
    if calls != ["read_file"]:
        return None
    before = old.content or ""
    if "[tool result compacted:" not in before or key in before:
        return None
    tokens = estimate((old,))
    row = source[start:end]
    for pct in (95, 90, 80, 60, 40, 0):
        left = source.rfind("\n", 0, head * pct // 100)
        right = source.find("\n", len(source) - tail * pct // 100)
        first = source[: left + 1]
        last = source[right + 1 :] if right >= 0 else ""
        body = f"{first}[...]\n{row}\n[...]\n{last}"
        snippet = result.model_copy(
            update={
                "output": body,
                "output_truncated": True,
                "output_chars": len(source),
            }
        ).model_dump_json(exclude_none=True)
        if len(snippet) > len(before):
            continue
        updated = old.model_copy(update={"content": snippet})
        if estimate((updated,)) <= tokens:
            return (*projected[:index], updated, *projected[index + 1 :])
    return None
