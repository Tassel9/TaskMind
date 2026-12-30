"""Opt-in, context-local preference decisions for isolated measurements.

No RPC switch and no persistent log. Emit stable internal codes and counters,
never prompts, values, message text, identifiers supplied by the user or SDK errors.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_events: ContextVar[list[dict] | None] = ContextVar(
    "preference_diagnostics", default=None
)
_CODE = re.compile(r"[a-z][a-z0-9_]{0,55}")


@contextmanager
def capture() -> Iterator[list[dict]]:
    events: list[dict] = []
    token = _events.set(events)
    try:
        yield events
    finally:
        _events.reset(token)


def note(stage: str, reason: str, **counts: int | bool) -> None:
    sink = _events.get()
    if sink is None or len(sink) >= 96:
        return
    if not (_CODE.fullmatch(stage) and _CODE.fullmatch(reason)):
        return
    metrics = {
        k: v for k, v in counts.items() if _CODE.fullmatch(k) and type(v) in (int, bool)
    }
    sink.append({"stage": stage, "reason": reason, "metrics": metrics})
