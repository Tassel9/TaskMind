"""Run-local comparison of consecutive main requests, independent of cache usage."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .types import ApiStyle, ModelRequest

type Source = ApiStyle | Literal["model_request"]


class RequestPrefix(BaseModel):
    """Only counts and flags enter the trace. Responses counts input items.

    The SDK can transform its input further. Only the provider's usage reports
    a cache hit. An initial request has no comparison, even with a warm cache.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Source
    current_messages: int = Field(ge=0)
    previous_messages: int | None = Field(default=None, ge=0)
    common_messages: int | None = Field(default=None, ge=0)
    messages_preserved: bool | None = None
    tools_changed: bool | None = None
    system_changed: bool | None = None
    settings_changed: bool | None = None
    preserved: bool | None = None


def _digest(value: Any) -> bytes:
    # Preserve field order, including nested tool schemas and argument strings.
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).digest()


@dataclass(frozen=True, slots=True)
class _Snapshot:
    source: Source
    messages: tuple[bytes, ...]
    tools: bytes
    system: bytes
    settings: bytes

    def compare(self, previous: _Snapshot | None) -> RequestPrefix:
        count = len(self.messages)
        if previous is None or previous.source != self.source:
            return RequestPrefix(source=self.source, current_messages=count)
        common = 0
        for old, new in zip(previous.messages, self.messages, strict=False):
            if old != new:
                break
            common += 1
        intact = common == len(previous.messages)
        tools_changed = self.tools != previous.tools
        system_changed = self.system != previous.system
        settings_changed = self.settings != previous.settings
        return RequestPrefix(
            source=self.source,
            current_messages=count,
            previous_messages=len(previous.messages),
            common_messages=common,
            messages_preserved=intact,
            tools_changed=tools_changed,
            system_changed=system_changed,
            settings_changed=settings_changed,
            preserved=intact
            and not (tools_changed or system_changed or settings_changed),
        )


@dataclass(slots=True)
class _Capture:
    request_id: int
    observed: bool = False
    snapshot: _Snapshot | None = None


_capture: ContextVar[_Capture | None] = ContextVar("request_prefix", default=None)


def observe_sdk_input(
    request: ModelRequest, source: Source, kwargs: dict[str, Any]
) -> None:
    """Observe exactly the adapter's SDK arguments, before dispatch or retry."""
    capture = _capture.get()
    if capture is None or capture.request_id != id(request):
        return
    capture.observed = True
    try:
        items = kwargs["input" if source == ApiStyle.RESPONSES else "messages"]
        capture.snapshot = _Snapshot(
            source=source,
            messages=tuple(_digest(item) for item in items),
            tools=_digest(kwargs.get("tools", ())),
            system=_digest(kwargs.get("system")),
            settings=_digest(
                (
                    kwargs.get("model"),
                    kwargs.get("tool_choice"),
                    kwargs.get("extra_body"),
                )
            ),
        )
    except Exception:
        # SDK extensions can accept non-JSON inputs. Never log or reject them.
        capture.snapshot = None


class PrefixTracker:
    """One per Run, including when local prefix reuse is disabled."""

    def __init__(self) -> None:
        self._previous: _Snapshot | None = None
        self.observation: RequestPrefix | None = None

    @contextmanager
    def track(self, request: ModelRequest) -> Iterator[None]:
        capture = _Capture(id(request))
        token = _capture.set(capture)
        try:
            yield
            if not capture.observed:
                # Custom adapters expose only the generic request representation.
                try:
                    data = request.model_dump(
                        mode="json", exclude={"messages": {"__all__": {"reasoning"}}}
                    )
                    observe_sdk_input(request, "model_request", data)
                except Exception:
                    capture.snapshot = None
            current = capture.snapshot
            self.observation = current.compare(self._previous) if current else None
            self._previous = current
        finally:
            _capture.reset(token)
