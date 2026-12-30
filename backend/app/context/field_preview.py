"""Keep one explicitly requested field per file under the ordinary token cap."""

from __future__ import annotations

import re
from collections.abc import Callable

from app.harness.preview_v2 import _call_path, _receipt
from app.models.types import Message, MessageRole

from .blocks import ToolRoundBlock, partition_messages

# Only direct, unconditional lists of field values from named text files.
# Do not infer a column from the files or infer which sources the user meant.
_FIELD = re.compile(
    r"(?:提取|给出|返回|列出|输出|摘录)\s*(?:所有|全部|每份文件的)?\s*"
    r"[`“「]?([A-Za-z][A-Za-z0-9_]{1,63})[`”」]?\s*(?:的)?值"
)
_PATH = re.compile(
    r"(?<![A-Za-z0-9_./\\-])[A-Za-z0-9_-]+\.(?:txt|log|ini|conf|env)"
    r"(?![A-Za-z0-9_./\\-])",
    re.I,
)
_FILTER = re.compile(
    r"排除|忽略|不要|禁止|条件|如果|仅当|满足|若|除外|跳过|筛选|比较|"
    r"最新|替换|更新|汇总|合计|同时|并且|以及|解释|分析|原因|排序"
)


def field_preview(
    messages: tuple[Message, ...],
    *,
    query: str,
    keep: int,
    max_chars: int,
    estimate: Callable[[tuple[Message, ...]], int],
    limit: int,
) -> tuple[tuple[Message, ...], int] | None:
    """Replace old results in place. Never fetch data or modify stored history."""
    if not query or len(query) > 4096 or _FILTER.search(query):
        return None
    keys = _FIELD.findall(query)
    if len(keys) != 1:
        return None
    key = keys[0]
    prompt = _PATH.sub(" ", query)
    # Veto a second named field or criterion, even if it does not occur in
    # the files. Only the built-in read tool can also be mentioned.
    if re.findall(r"[A-Za-z][A-Za-z0-9_]*", prompt.replace("read_file", " ")) != [key]:
        return None
    paths = _PATH.findall(query)
    if not 2 <= len(paths) <= 32 or len(set(p.casefold() for p in paths)) != len(paths):
        return None
    blocks = partition_messages(messages)
    rounds = blocks[-len(paths) :]
    prefix = messages[: -2 * len(paths)]
    if (
        len(rounds) <= keep
        or len(rounds) != len(paths)
        or not prefix
        or prefix[-1].role != MessageRole.USER
        or prefix[-1].name
        or prefix[-1].content != query
        or any(m.tool_calls or m.role == MessageRole.TOOL for m in prefix)
    ):
        return None
    result = list(prefix)
    seen = set()
    shortened = 0
    match = re.compile(rf"(?<![\w.-]){key}(?![\w.-])", re.I | re.ASCII)
    for i, (block, path) in enumerate(zip(rounds, paths, strict=True)):
        if not isinstance(block, ToolRoundBlock) or len(block.messages) != 2:
            return None
        assistant, tool = block.messages
        call = assistant.tool_calls[0]
        if call.name != "read_file" or _call_path(call) != path or call.id in seen:
            return None
        seen.add(call.id)
        # The same receipt validator as record_preview_v2 checks the complete
        # tool pair, unique JSON keys, original length, SHA-256 and archive ID.
        receipt = _receipt(messages, call.id)
        if not receipt or not receipt.evidence_id or receipt.output_truncated:
            return None
        body = receipt.output or ""
        rows = [row for row in body.splitlines() if match.search(row)]
        if len(rows) != 1 or not re.fullmatch(
            rf"{key}[ \t]*=[ \t]*[A-Za-z0-9_.:-]{{1,128}}", rows[0]
        ):
            return None
        if i < len(paths) - keep:
            preview = receipt.model_copy(
                update={"output": rows[0], "output_truncated": True}
            ).model_dump_json(exclude_none=True)
            projected = tool.model_copy(update={"content": preview})
            if len(preview) > max_chars or estimate((projected,)) >= estimate((tool,)):
                return None
            tool = projected
            shortened += 1
        result.extend((assistant, tool))
    projected = tuple(result)
    if estimate(projected) > limit:
        return None
    return projected, shortened
