"""In-process lifetime of a single Run attempt and its delegated work."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass(slots=True, eq=False)
class RunScope:
    # Object identity distinguishes attempts even when a test store reuses IDs.
    parent: RunScope | None
    started: bool = False
    stopped: bool = False
    run_id: str | None = None
    committing: bool = False
    pause_requested: bool = False
    sandbox_files: dict[str, tuple[tuple[str, bytes], ...]] = field(
        default_factory=dict, repr=False
    )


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


def begin_terminal_commit(run_id: str) -> None:
    """Choose the terminal writer before the first checkpoint write can yield."""
    scope = current_run_scope.get()
    # Delegated runtimes can inherit the parent's context without owning it.
    if scope is not None and scope.run_id == run_id:
        ensure_active()
        scope.committing = True
