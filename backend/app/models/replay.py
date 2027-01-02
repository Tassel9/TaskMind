"""Provider tool continuations, confined to a single foreground or child run."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from .types import DEEPSEEK_1214, LOCAL_DEEPSEEK, Message, ModelRequest, ModelResponse


@dataclass(frozen=True, slots=True, repr=False)
class Replay:
    message: Message
    provider: str
    model: str
    text: str
    blocks: tuple[dict[str, Any], ...]


_replays: ContextVar[dict[int, Replay] | None] = ContextVar("replays", default=None)


@contextmanager
def tool_replays() -> Iterator[None]:
    # Canonical messages stay clean for events, checkpoints and persistence.
    entries: dict[int, Replay] = {}
    token = _replays.set(entries)
    try:
        yield
    finally:
        entries.clear()
        _replays.reset(token)


def deepseek_tool_mode(request: ModelRequest, provider: str) -> bool:
    if provider == LOCAL_DEEPSEEK:
        return (
            request.model == DEEPSEEK_1214 and bool(request.tools)
            and request.extra_body.get("reasoning_effort") != "none"
        )
    if provider != "deepseek":
        return False
    # DeepSeek defaults to high effort when the client leaves thinking unset.
    thinking = request.extra_body.get("thinking")
    return bool(request.tools) and (
        thinking == {"type": "enabled"}
        or (thinking is None and request.model in {"deepseek-flash", "deepseek-v4-pro"})
    )


def remember(message: Message, request: ModelRequest, response: ModelResponse) -> None:
    entries = _replays.get()
    if entries is None or not request.model or not request.tools:
        return
    thinking = request.extra_body.get("thinking")
    blocks = ()
    if response.provider == "anthropic" and thinking == {"type": "adaptive"}:
        # Preserve original signatures. Never retain raw text/tool blocks.
        blocks = tuple(
            block
            for block in (response.raw or {}).get("content", ())
            if block.get("type") in ("thinking", "redacted_thinking")
        )
    elif not deepseek_tool_mode(request, response.provider):
        return
    entries[id(message)] = Replay(
        message,
        response.provider,
        request.model,
        response.message.reasoning or "",
        blocks,
    )


def replay_for(
    message: Message, provider: str | None, model: str | None
) -> Replay | None:
    # Identity prevents matching a prior turn or an identical repeated tool call.
    entry = (_replays.get() or {}).get(id(message))
    if (
        entry
        and entry.message is message
        and (provider, model) == (entry.provider, entry.model)
    ):
        return entry
    return None
