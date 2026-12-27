"""Stateless, per-request allocation of a soft tool-result budget."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from math import ceil, floor, isfinite
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.types import Message

    from .budget import ContextBudget


class BudgetMode(StrEnum):
    BASE = "base"
    FIXED = "fixed"
    WATERMARK = "watermark"
    DYNAMIC = "dynamic"
    USAGE = "usage"
    EMA = "ema"
    GROWTH = "growth"
    SHARED = "shared"


@dataclass(frozen=True, slots=True)
class BudgetSignal:
    """Only prior settled input and pre-dispatch headroom belong here."""

    headroom: int
    prev_estimate: int
    prev_input: int
    ratio: float = 1.0
    growth: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class SharedComponents:
    """Trusted injection slices for this request, never serialized in events."""

    capacity: int
    messages: tuple[Message, ...]


@dataclass(frozen=True, slots=True)
class Allocation:
    """Token counts and decision codes only. Forecast excludes the reserve."""

    mode: BudgetMode
    base: int
    ceiling: int
    effective: int
    reason: str
    forecast: int
    reserve: int
    delta: int
    shared_capacity: int | None = None
    shared_used: int | None = None
    shared_available: int | None = None


def allocate(
    *,
    mode: BudgetMode,
    budget: ContextBudget,
    total: int,
    tool_tokens: int,
    signal: BudgetSignal | None,
    high_ratio: float = 0.60,
    shared_capacity: int | None = None,
    shared_used: int | None = None,
) -> Allocation:
    """Keep complete receipts only when the selected policy admits them.

    The measured input and EMA adjust the soft-line comparison alone. Window
    and execution-chain checks always use the original conservative estimate.
    """
    base = ceiling = budget.tool_result_budget_tokens
    forecast = max(0, total)
    reserve = 0
    delta = max(0, total - signal.prev_estimate) if signal else 0
    if mode != BudgetMode.SHARED:
        shared_capacity = shared_used = None
    available = None
    if shared_capacity is not None:
        available = (
            max(0, shared_capacity - shared_used)
            if (shared_used is not None and 0 <= shared_used <= total)
            else 0
        )

    def result(reason: str, effective: int = base) -> Allocation:
        return Allocation(
            mode,
            base,
            ceiling,
            effective,
            reason,
            forecast,
            reserve,
            delta,
            shared_capacity,
            shared_used,
            available,
        )

    if mode == BudgetMode.BASE:
        return result("base")
    if signal is None:
        return result("no_signal")
    if not 0 <= tool_tokens <= total or not 0 < high_ratio <= 1:
        return result("invalid_input")
    if signal.prev_estimate <= 0 or signal.prev_input <= 0 or not delta:
        return result("invalid_growth")
    if signal.headroom <= total + budget.reserved_output_tokens:
        return result("headroom")
    hard = min(
        budget.input_budget, budget.hard_trigger_tokens, budget.compact_ceiling_tokens
    )
    if total >= hard:
        return result("hard_limit")

    high = max(base, floor(budget.target_tokens * high_ratio))
    ceiling = high
    if mode == BudgetMode.FIXED:
        return result("fixed", high)
    if mode == BudgetMode.WATERMARK:
        if tool_tokens > high:
            return result("above_high")
        return result("watermark", high)

    if mode == BudgetMode.USAGE:
        forecast = signal.prev_input + delta
    elif mode == BudgetMode.EMA:
        scaled = delta * signal.ratio
        if not isfinite(scaled) or scaled <= 0:
            return result("invalid_ratio")
        forecast = signal.prev_input + ceil(scaled)
    elif mode == BudgetMode.GROWTH:
        reserve = max((delta, *signal.growth[-2:]))
    elif mode not in (BudgetMode.DYNAMIC, BudgetMode.SHARED):
        return result("unsupported")

    # Keep the strict soft boundary even when just one token is left.
    limit = min(budget.trigger_tokens, hard)
    ceiling = max(base, min(high, limit - 1 - (forecast - tool_tokens) - reserve))
    # The full input already includes these components. Their unused allowance
    # only caps the loan; it never increases the request or Run headroom.
    soft_ceiling = ceiling
    if available is not None:
        ceiling = min(ceiling, base + available)
    if tool_tokens <= base:
        return result("within_base")
    if tool_tokens > high:
        return result("above_high")
    if tool_tokens > soft_ceiling:
        return result("soft_limit")
    if tool_tokens > ceiling:
        return result("shared_limit")
    return result("granted", tool_tokens)
