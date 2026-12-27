"""Bounded, request-only projection of one explicitly requested historical read.

Never retrieve a body here. An archived reference is a pointer for the existing
permission-checked tools, not permission to run them or a claim about current data.
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.models.types import Message, MessageRole, ToolCall, ToolPermission, ToolResult

from .preview import _ID

if TYPE_CHECKING:
    from app.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# Delimit the whole path. Never match the basename of an absolute/escaping path.
_PATH = re.compile(
    r"""(?:^|[\s"'“‘（(《【，：`])([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)*\.[A-Za-z][A-Za-z0-9]{0,9})(?![A-Za-z0-9_/\\.-])"""
)
_FRESH_OR_AMBIGUOUS = re.compile(
    r"今天|现值|现行|变化|刚刚|合计|总计|表尾|汇总|同时|"
    r"最新|最后|当前|现在|目前|即时|实时|刚才|磁盘|重新|再读|重读|更新|更改|修改|变更|版本|覆盖|对比|比较|排除|不要|忽略|以.+为准"
    r"|\b(?:current|latest|last|newest|now|updated?|changed?|version|reread|re-read|compare|ignore|except|not)\b",
    re.I,
)
REFERENCE_NAME = "taskmind_evidence_reference"


def requested_record(query: str) -> tuple[str, str] | None:
    """Recognize a single literal workspace path and identifier. Never infer a file."""
    if not query or len(query) > 4096 or _FRESH_OR_AMBIGUOUS.search(query):
        return None
    matches = list(_PATH.finditer(query))
    if len(matches) != 1:
        return None
    match = matches[0]
    path = match.group(1).replace("\\", "/")
    if len(path) > 180 or any(part in {"", ".", ".."} for part in path.split("/")):
        return None
    rest = query[: match.start(1)] + " " + query[match.end(1) :]
    # A second file may have no preceding space in CJK text.
    if re.search(r"\.[A-Za-z]", rest):
        return None
    keys = {k for k in _ID.findall(rest) if any(c.isdigit() for c in k)}
    return (path, keys.pop()) if len(keys) == 1 else None


def _unique_fields(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate field")
    return result


def _call_path(call: ToolCall) -> str | None:
    args = call.arguments
    if isinstance(args, str):
        try:
            args = json.loads(args, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            return None
    if not isinstance(args, dict) or (
        call.name == "read_file" and set(args) != {"path"}
    ):
        return None
    path = args.get("path")
    return path.replace("\\", "/") if isinstance(path, str) and path else None


def requested_call_id(messages: Sequence[Message], query: str) -> str | None:
    """Resolve one unambiguous read. Useful for protecting whole tool rounds."""
    target = requested_record(query)
    if not target:
        return None
    path, _ = target
    found = None
    for m in messages:
        for call in m.tool_calls:
            if found and call.name == "run_shell_command":
                return None
            if call.name not in {"read_file", "write_file"}:
                continue
            actual = _call_path(call)
            if not actual:
                return None
            if posixpath.normpath(actual).casefold() != path.casefold():
                continue
            if found or actual != path or m.role != MessageRole.ASSISTANT:
                return None
            if call.name == "read_file":
                found = call.id
    if not found or sum(c.id == found for m in messages for c in m.tool_calls) != 1:
        return None
    return found


def _receipt(messages: Sequence[Message], call_id: str) -> ToolResult | None:
    from app.context.blocks import ToolRoundBlock, partition_messages

    matches = [m for m in messages if m.tool_call_id == call_id]
    if len(matches) != 1:
        return None
    original = matches[0]
    if original.name != "read_file" or not any(
        isinstance(b, ToolRoundBlock) and original in b.messages[1:]
        for b in partition_messages(messages)
    ):
        return None
    try:
        fields = json.loads(original.content or "", object_pairs_hook=_unique_fields)
        result = ToolResult.model_validate(fields, strict=True)
    except (ValueError, RecursionError):
        return None
    if (
        not result.success
        or result.error is not None
        or result.evidence_error is not None
        or result.tool_name != "read_file"
        or result.tool_call_id != call_id
        or not result.output
    ):
        return None
    if result.output_truncated:
        if not result.evidence_id or (result.output_chars or 0) <= len(result.output):
            return None
    elif result.output_chars not in (None, len(result.output)):
        return None
    if result.evidence_id is not None or result.output_sha256 is not None:
        if (
            not re.fullmatch("[0-9a-f]{32}", result.evidence_id or "")
            or not re.fullmatch("[0-9a-f]{64}", result.output_sha256 or "")
            or result.output_chars is None
        ):
            return None
        if (
            not result.output_truncated
            and hashlib.sha256(result.output.encode()).hexdigest()
            != result.output_sha256
        ):
            return None
    return result


@dataclass(frozen=True)
class RecordPreview:
    """A complete replacement JSON preview or a standalone archive reference."""

    call_id: str
    query: str
    payload: str
    reference: Message | None
    row: str | None

    def project(self, messages: tuple[Message, ...]) -> tuple[Message, ...] | None:
        # Work on the final projection after rolling summary and tool reduction.
        # Never reinsert a removed tool call or split a tool round.
        for i, old in enumerate(messages):
            if old.role == MessageRole.TOOL and old.tool_call_id == self.call_id:
                marker = (
                    "[tool result compacted: tool=read_file; "
                    f"tool_call_id={self.call_id};"
                )
                content = old.content or ""
                # Head/tail previews retain JSON-escaped text. A key alone may
                # survive a cut in the middle of its record, so compare the row.
                if self.row and (
                    json.dumps(self.row, ensure_ascii=False)[1:-1] in content
                ):
                    return None
                if old.name != "read_file" or not any(
                    line.startswith(marker) for line in content.split("\n")
                ):
                    return None
                new = old.model_copy(update={"content": self.payload})
                return (*messages[:i], new, *messages[i + 1 :])
        if not self.reference or self.reference in messages:
            return None
        for i in range(len(messages) - 1, -1, -1):
            m = messages[i]
            if m.role == MessageRole.USER and not m.name and m.content == self.query:
                return (*messages[:i], self.reference, *messages[i:])
        return None

    def visible(self, messages: Sequence[Message]) -> bool:
        return any(
            (
                m.role == MessageRole.TOOL
                and m.tool_call_id == self.call_id
                and m.content == self.payload
            )
            or m == self.reference
            for m in messages
        )


async def bind_preview(
    messages: Sequence[Message],
    query: str,
    *,
    registry: ToolRegistry,
    conversation_id: str | None,
    available: set[str],
    allowed: frozenset[str] | None,
) -> RecordPreview | None:
    """Bind an existing receipt. Authorize references against this conversation only."""
    from app.evidence.tools import EvidenceReadTool
    from app.tools.builtin.read_file import ReadFileTool

    target = requested_record(query)
    if (
        not target
        or "read_file" not in available
        or "read_file" not in registry.names()
        or (allowed is not None and "read_file" not in allowed)
        or type(registry.get("read_file")) is not ReadFileTool
    ):
        return None
    path, key = target
    call_id = requested_call_id(messages, query)
    if not call_id:
        return None
    receipt = _receipt(messages, call_id)
    if receipt is None:
        return None
    source = receipt.output or ""
    reference = None
    if receipt.evidence_id:
        name = "evidence_read"
        if (
            not conversation_id
            or name not in registry.names()
            or (allowed is not None and name not in allowed)
            or (
                name not in available
                and not (registry.is_deferred(name) and "tool_search" in available)
            )
        ):
            return None
        reader = registry.get(name)
        if (
            type(reader) is not EvidenceReadTool
            or reader.definition.permission != ToolPermission.ALLOWED
        ):
            return None
        try:
            valid = await reader.matches_read_file(conversation_id, receipt)
        except Exception as exc:
            logger.warning(
                "Skipping optional preview verification (%s)", type(exc).__name__
            )
            return None
        if not valid:
            return None
        reference = Message(
            role=MessageRole.USER,
            name=REFERENCE_NAME,
            content=json.dumps(
                {
                    "kind": "historical read_file reference",
                    "path": path,
                    "requested_key": key,
                    "evidence_id": receipt.evidence_id,
                    "sha256": receipt.output_sha256,
                    "content_chars": receipt.output_chars,
                    "lookup": "evidence_read",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
    row = None
    if receipt.output_truncated:
        # A partial input cannot prove uniqueness, even if the key is already visible.
        # Keep complete visible lines intact. This is a veto, never a new preview.
        row = next(
            (
                line.rstrip("\r")
                for line in source.split("\n")[:-1]
                if len(line) <= 512
                and any(m.group() == key for m in _ID.finditer(line))
            ),
            None,
        )
        body = "[truncated read_file: verify against archived evidence]"
    else:
        matches = [m for m in _ID.finditer(source) if m.group() == key]
        if len(matches) != 1:
            return None
        at = matches[0].start()
        start = source.rfind("\n", 0, at) + 1
        end = source.find("\n", at)
        if end < 0:
            end = len(source)
        if end - start > 512:
            return None
        row = source[start:end].rstrip("\r")
        # A value in another row's notes is not a primary identifier. Only
        # self-describing rows can stand alone without a table header.
        if not _standalone_row(path, key, row):
            return None
        body = (
            ("[...]\n" if start else "")
            + row
            + ("\n[...]" if end < len(source) - 1 else "")
        )
    payload = receipt.model_copy(
        update={
            "output": body,
            "output_truncated": True,
            "output_chars": receipt.output_chars or len(source),
        }
    ).model_dump_json(exclude_none=True)
    return RecordPreview(call_id, query, payload, reference, row)


def _standalone_row(path: str, key: str, row: str) -> bool:
    if path.casefold().endswith((".csv", ".tsv")):
        return False
    fields = row.split()
    return bool(
        len(fields) > 1
        and fields[0] == key
        and all(re.fullmatch(r"[\w.-]+=[^\s=]+", field) for field in fields[1:])
    )
