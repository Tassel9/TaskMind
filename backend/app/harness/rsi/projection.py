"""Bounded projection of explicitly requested fields in complete read_file results."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, Field

from app.harness.preview_v2 import _call_path, _unique_fields
from app.models.types import Message, MessageRole, ToolResult

_REQUEST = re.compile(
    r"(?:^|[\s，。；;,])(?:请)?保留字段[ \t]*[：:][ \t]*"
    r"([A-Za-z0-9_]{1,64})(?=$|[\s，。；;！？])"
)
_ROW = re.compile(r"[a-zA-Z0-9_]+=\S+(?:[ \t]+[a-zA-Z0-9_]+=\S+)*")


class Retention(BaseModel):
    """The only tunable controls. The field comes from the current user turn."""

    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", revalidate_instances="always"
    )

    max_matches: int = Field(default=1, ge=1, le=8)
    context_lines: int = Field(default=0, ge=0, le=2)


def _excerpt(source: str, key: str, policy: Retention) -> str | None:
    """Keep all matching rows or abstain. Separate non-contiguous spans."""
    lines = source.split("\n")
    matches = []
    token = re.compile(r"(?:^|\s)" + re.escape(key) + "=")
    for i, line in enumerate(lines):
        if not token.search(line):
            continue
        if (
            len(line) > 512
            or not _ROW.fullmatch(line)
            or len(token.findall(line)) != 1
            or len(matches) >= policy.max_matches
        ):
            return None
        matches.append(i)
    if not matches:
        return None
    kept = set(matches)
    for i in matches:
        for step in (-1, 1):
            for distance in range(1, policy.context_lines + 1):
                j = i + step * distance
                if not (0 <= j < len(lines) and len(lines[j]) <= 512):
                    break
                if not _ROW.fullmatch(lines[j]):
                    break
                kept.add(j)
    out = []
    last = -1
    for i in sorted(kept):
        if i > last + 1:
            out.append("[...]")
        out.append(lines[i])
        last = i
    if last < len(lines) - 1:
        out.append("[...]")
    return "\n".join(out)


@dataclass(slots=True)
class Projection:
    """Per-run state. Only messages actually sent to the adapter count as hits."""

    policy: Retention
    key: str | None = field(repr=False)
    available: set[str] = field(default_factory=set)
    previews: dict[str, str] = field(default_factory=dict, repr=False)
    sent: set[str] = field(default_factory=set)

    @classmethod
    def for_query(cls, policy: Retention, query: str) -> Projection:
        match = _REQUEST.search(query) if query.count("保留字段") == 1 else None
        return cls(policy, match[1] if match else None)

    def bind(self, messages: Sequence[Message], *, authorized: bool) -> bool:
        """Check paths against the original history, even on reused prefixes.

        Return False when a previously visible snippet must be invalidated.
        """
        from app.context.blocks import ToolRoundBlock, partition_messages

        valid: dict[str, str] = {}
        if authorized and self.key:
            ids = Counter(call.id for m in messages for call in m.tool_calls)
            responses = Counter(m.tool_call_id for m in messages if m.tool_call_id)
            paths: Counter[str] = Counter()
            for block in partition_messages(messages):
                for m in block.messages:
                    for call in m.tool_calls:
                        if call.name != "read_file":
                            valid.clear()
                            continue
                        path = _call_path(call)
                        if (
                            not path
                            or ":" in path
                            or any(p in {"", ".", ".."} for p in path.split("/"))
                        ):
                            valid.clear()
                            continue
                        name = path.casefold()
                        paths[name] += 1
                        if (
                            isinstance(block, ToolRoundBlock)
                            and len(block.messages) == 2
                            and ids[call.id] == 1
                            and responses[call.id] == 1
                        ):
                            valid[call.id] = name
            valid = {k: v for k, v in valid.items() if paths[v] == 1}
        stale = self.previews.keys() - valid.keys()
        for call_id in stale:
            del self.previews[call_id]
        self.available = set(valid)
        return not stale

    def shorten(
        self, message: Message, *, require_savings: bool = True
    ) -> Message | None:
        """Validate and project. A separately budgeted view can skip wire savings."""
        call_id = message.tool_call_id
        if (
            not self.key
            or not call_id
            or call_id not in self.available
            or message.role != MessageRole.TOOL
            or message.name != "read_file"
        ):
            return None
        try:
            data = json.loads(message.content or "", object_pairs_hook=_unique_fields)
            result = ToolResult.model_validate(data, strict=True)
            source = result.output
            if (
                result.tool_name != message.name
                or result.tool_call_id != call_id
                or not result.success
                or result.error
                or result.evidence_error
                or not source
                or result.output_truncated
                or result.output_chars not in (None, len(source))
            ):
                return None
            digest = hashlib.sha256(source.encode()).hexdigest()
            if result.output_sha256 not in (None, digest):
                return None
            if result.evidence_id is not None and not (
                re.fullmatch("[0-9a-f]{32}", result.evidence_id)
                and result.output_sha256
                and result.output_chars
            ):
                return None
            body = _excerpt(source, self.key, self.policy)
            if body is None:
                return None
            payload = result.model_copy(
                update={
                    "output": body,
                    "output_chars": len(source),
                    "output_sha256": digest,
                    "output_truncated": True,
                }
            ).model_dump_json(exclude_none=True)
        except (ValueError, RecursionError):
            return None
        if require_savings and len(payload) >= len(message.content or ""):
            return None
        self.previews[call_id] = payload
        return message.model_copy(update={"content": payload})

    def record(self, messages: Sequence[Message]) -> None:
        for m in messages:
            if (
                m.role == MessageRole.TOOL
                and m.tool_call_id
                and m.content
                and m.content == self.previews.get(m.tool_call_id)
            ):
                self.sent.add(m.tool_call_id)
