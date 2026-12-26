"""In-process lifetime of a single Run attempt and its delegated work."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(slots=True, eq=False)
class RunScope:
    # Object identity distinguishes attempts even when a test store reuses IDs.
    parent: RunScope | None
    started: bool = False
    stopped: bool = False


current_run_scope: ContextVar[RunScope | None] = ContextVar(
    "taskmind_run_scope", default=None
)


def ensure_active() -> None:
    """Keep already issued receipts, but never start work for a stopped ancestor."""
    scope = current_run_scope.get()
    while scope is not None:
        if scope.stopped:
            raise asyncio.CancelledError
        scope = scope.parent
