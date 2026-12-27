"""Optional low watermark for a user's explicitly bounded sequence of reads."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Callable

from app.models.types import Message, MessageRole, ToolResult

from .blocks import ToolRoundBlock, partition_messages

_WINDOW = re.compile(
    r"(?:最近|最后|末尾)\s*(\d{1,3}|[一二两三四五六七八九十])\s*(?:个|份|轮|次|条)"
    r"|\b(?:last|most recent)\s+([0-9]{1,3})\s+(?:files?|reads?|results?|rounds?)\b",
    re.I,
)
_NUMBERS = {c: i for i, c in enumerate("〇一二三四五六七八九十")} | {"两": 2}
_OTHER_DEPENDENCY = re.compile(
    r"全部|所有|最早|第.{1,4}(?:个|份|轮|次|条)|第一|之前|此前|先前|以外|除外|"
    r"不要|忽略|排除|分别|回顾|汇总每|[A-Za-z0-9]+[-_][A-Za-z0-9]*\d|"
    r"\b(?:all|except|first|previous|older|earliest|not|ignore|each)\b",
    re.I,
)


def _window(query: str) -> int | None:
    if not query or len(query) > 4096 or _OTHER_DEPENDENCY.search(query):
        return None
    matches = _WINDOW.findall(query)
    if len(matches) != 1:
        return None
    number = matches[0][0] or matches[0][1]
    return int(number) if number.isdecimal() else _NUMBERS.get(number)


_ARCHIVED = "已成功读取，正文已归档，可按 evidence_id 回查。"


def _receipt(
    block: ToolRoundBlock, query: str, seen: set[str], *, protected: bool
) -> Message | None:
    """Preserve the call path and metadata of each archived read."""
    assistant, *results = block.messages
    if len(results) != 1 or assistant.content:
        return None
    call = assistant.tool_calls[0]
    msg = results[0]
    if call.name != "read_file" or msg.name != call.name:
        return None
    try:
        args = call.arguments
        if isinstance(args, str):
            args = json.loads(args)
        if not isinstance(args, dict) or set(args) != {"path"}:
            return None
        path = args.get("path")
        if not isinstance(path, str) or not path:
            return None
        name = posixpath.normpath(path.replace("\\", "/")).casefold()
        if name in seen or name in (".", "..") or name.startswith(("/", "../")):
            return None
        seen.add(name)
        search = query.replace("\\", "/").casefold()
        # A starting point is retained in the tool call. Protect other named inputs.
        search = re.sub(r"从\s*" + re.escape(name) + r"\s*开始", "", search)
        if posixpath.basename(name) in search:
            return None
        r = ToolResult.model_validate_json(msg.content or "", strict=True)
        if not (
            r.tool_call_id == call.id
            and r.tool_name == call.name
            and r.success
            and not r.error
            and not r.evidence_error
            and r.output
            and re.fullmatch("[0-9a-f]{32}", r.evidence_id or "")
            and re.fullmatch("[0-9a-f]{64}", r.output_sha256 or "")
        ):
            return None
        if r.output_truncated:
            return msg if not protected and r.output == _ARCHIVED else None
        if (
            r.output_chars != len(r.output)
            or r.output_sha256 != hashlib.sha256(r.output.encode()).hexdigest()
        ):
            return None
        if protected:
            return msg
        receipt = r.model_copy(update={"output": _ARCHIVED, "output_truncated": True})
        return msg.model_copy(
            update={"content": receipt.model_dump_json(exclude_none=True)}
        )
    except (ValueError, RecursionError):
        return None


def batch_receipts(
    messages: tuple[Message, ...],
    *,
    query: str,
    target: int,
    keep: int,
    estimate: Callable[[tuple[Message, ...]], int],
) -> tuple[tuple[Message, ...], int] | None:
    """Project a continuous read sequence to a bounded set of evidence receipts.

    Never remove the path history. Keep the requested window of recent reads
    verbatim. Fall back to normal projection if the target is unreachable.
    """
    window = _window(query)
    if not window:
        return None
    protect = max(keep, window)
    blocks = partition_messages(messages)
    start = next(
        (
            i
            for i in range(len(blocks) - 1, -1, -1)
            if blocks[i].messages[0].role == MessageRole.USER
        ),
        None,
    )
    if start is None or blocks[start].messages[0].content != query:
        return None
    tail = blocks[start + 1 :]
    if len(tail) <= protect or not all(
        isinstance(b, ToolRoundBlock)
        and len(b.messages) == 2
        and b.messages[0].tool_calls[0].name == "read_file"
        for b in tail
    ):
        return None
    prior = tuple(m for b in blocks[: start + 1] for m in b.messages)
    old_results = tuple(m for m in prior if m.role == MessageRole.TOOL)
    results = tuple(b.messages[-1] for b in tail)
    if estimate(old_results + results) <= target:
        return None
    # A repeated file, failed read or partial final result cannot establish
    # which distinct, successful reads belong in the requested window.
    candidates = []
    seen: set[str] = set()
    for i, block in enumerate(tail):
        if not isinstance(block, ToolRoundBlock):
            return None
        protected = i >= len(tail) - protect
        receipt = _receipt(block, query, seen, protected=protected)
        if receipt is None:
            return None
        if not protected:
            candidates.append(receipt)
    compacted = []
    count = 0
    for n, receipt in enumerate(candidates, 1):
        count += int(receipt != results[n - 1])
        compacted.append(receipt)
        if count and estimate(old_results + tuple(compacted) + results[n:]) <= target:
            prefix = tuple(
                m for b, r in zip(tail, compacted) for m in (b.messages[0], r)
            )
            return prior + prefix + tuple(
                m for b in tail[n:] for m in b.messages
            ), count
    return None
