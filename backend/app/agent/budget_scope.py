"""A Run's model call budget covers its summaries, descendants and resumptions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING
from uuid import uuid4

from app.models.types import ModelUsage
from app.run_scope import ensure_active

from .budget import (
    RunBudget,
    RunBudgetConfig,
    RunBudgetDecision,
    RunBudgetReason,
    RunBudgetStatus,
    chargeable_tokens,
)

if TYPE_CHECKING:
    from app.checkpoint.model_requests import ModelRequestStore, RequestTotals


current_budget_scope: ContextVar[BudgetScope | None] = ContextVar(
    "taskmind_budget_scope", default=None
)


class BudgetScope:
    """Nested loops share the outer ledger while keeping tighter local limits."""

    def __init__(
        self, run_id: str, budget: RunBudget, store: ModelRequestStore | None
    ) -> None:
        self.run_id = run_id
        self.budget = budget
        self.parent = current_budget_scope.get()
        self.root = self.parent.root if self.parent else self
        self.store = self.root.store if self.parent else store
        self.lock = self.root.lock if self.parent else asyncio.Lock()
        self.calls = self.tokens = self.unknown = 0
        self.closed = False

    @asynccontextmanager
    async def activate(self, *, recovering: bool) -> AsyncIterator[BudgetScope]:
        if not self.parent and self.store and recovering:
            self._restore(await self.store.totals(self.run_id))
        token = current_budget_scope.set(self)
        try:
            yield self
        finally:
            self.closed = True
            current_budget_scope.reset(token)

    def _restore(self, totals: RequestTotals) -> None:
        self.calls = totals.calls
        self.tokens = totals.tokens
        self.unknown = totals.unknown

    def _lineage(self) -> Iterator[BudgetScope]:
        scope: BudgetScope | None = self
        while scope is not None:
            yield scope
            scope = scope.parent

    def ensure_active(self) -> None:
        ensure_active()
        if any(scope.closed for scope in self._lineage()):
            raise asyncio.CancelledError

    def evaluate(
        self, *, extra_calls: int = 0
    ) -> tuple[RunBudgetDecision, RunBudgetConfig]:
        """Keep one reporting turn for each waiting ancestor."""
        self.ensure_active()
        for depth, scope in enumerate(self._lineage()):
            decision = scope.budget.evaluate(
                ModelUsage(),
                chargeable_tokens_override=scope.tokens,
                model_calls_override=scope.calls,
            )
            config = scope.budget.config
            if decision.exceeded:
                return decision, config
            if config.enabled and scope.calls + depth + extra_calls >= (
                config.hard_model_calls
            ):
                reason = (
                    RunBudgetReason.PARENT_RESERVE
                    if depth
                    else RunBudgetReason.MODEL_CALLS
                )
                return decision.model_copy(
                    update={"status": RunBudgetStatus.EXCEEDED, "reason": reason}
                ), config
            if scope is self:
                local = decision, config
        return local

    def decision(self, *, extra_calls: int = 0) -> RunBudgetDecision:
        return self.evaluate(extra_calls=extra_calls)[0]

    async def reserve(self, kind: str) -> str | None:
        """Commit one slot before issuing a provider request, even on failure."""
        async with self.lock:
            if self.decision().exceeded:
                return None
            request_id = uuid4().hex
            if self.store:

                def may_dispatch(totals: RequestTotals) -> bool:
                    self.root._restore(totals)
                    return not self.decision().exceeded

                if not await self.store.reserve(
                    request_id=request_id,
                    owner_run_id=self.root.run_id,
                    caller_run_id=self.run_id,
                    kind=kind,
                    may_dispatch=may_dispatch,
                ):
                    return None
            for scope in self._lineage():
                scope.calls += 1
                scope.unknown += 1
            self.ensure_active()
            return request_id

    async def settle(self, request_id: str, usage: ModelUsage) -> None:
        """Book the response first, then suppress late content and tool calls."""
        if self.store is None:
            await self._settle(request_id, usage)
        else:
            write = asyncio.create_task(self._settle(request_id, usage))
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                await write
                raise
        self.ensure_active()

    async def _settle(self, request_id: str, usage: ModelUsage) -> None:
        known = bool(usage.input_tokens or usage.output_tokens or usage.total_tokens)
        tokens = chargeable_tokens(usage) if known else None
        async with self.lock:
            if self.store:
                await self.store.settle(request_id, usage, tokens)
            for scope in self._lineage():
                scope.calls += max(0, usage.model_calls - 1)
                if tokens is not None:
                    scope.tokens += tokens
                    scope.unknown -= 1
