"""Local estimate for the first soft-limit decision on official Flash."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from app.models.adapter import ModelAdapter
from app.models.types import ApiStyle, Message, MessageRole

from .blocks import ConversationBlock, SystemBlock, partition_messages
from .budget import ContextBudget
from .reducers.conversation import ConversationReducer

# CNY / 1M tokens, Flash 1214 off-peak. Forecasts never update the usage ledger.
_HIT, _MISS, _OUTPUT = 0.02, 1.0, 4.0
_REPEAT_HIT_FRACTION = 0.95
_EXPECTED_SUMMARY_TOKENS = 128


@dataclass(frozen=True, slots=True)
class FlashCostWindow:
    adapter: ModelAdapter
    headroom: int
    calls: int

    def decide(
        self,
        *,
        provider: str | None,
        model: str | None,
        reducer: ConversationReducer,
        history: tuple[Message, ...],
        current: tuple[Message, ...],
        budget: ContextBudget,
        prepared: int,
        estimate: Callable[[tuple[Message, ...]], int],
    ) -> Literal["compact", "defer"] | None:
        if (
            provider != "deepseek"
            or model != "deepseek-flash"
            or self.adapter.provider != provider
            or self.adapter.config.api_style != ApiStyle.CHAT_COMPLETIONS
            or (self.adapter.config.base_url or "").rstrip("/")
            != "https://api.deepseek.com"
            or not budget.trigger_tokens
            <= prepared
            < min(
                budget.compact_ceiling_tokens,
                budget.hard_trigger_tokens,
                budget.input_budget,
            )
            or prepared + budget.reserved_output_tokens >= self.headroom
            or self.calls < 1
            or not reducer.uses_model(self.adapter, model)
            or not current
            or [m.role for m in current if m.role != MessageRole.SYSTEM]
            != [MessageRole.USER]
            or any(m.tool_calls or m.tool_call_id for m in current)
        ):
            return None
        # With no tool blocks or prior summary the normal reducer folds exactly
        # the completed pairs preceding the protected recent pairs.
        pairs = []
        for block in partition_messages(history):
            if isinstance(block, SystemBlock):
                continue
            if not isinstance(block, ConversationBlock) or tuple(
                m.role for m in block.messages
            ) != (MessageRole.USER, MessageRole.ASSISTANT):
                return None
            pairs.append(block)
        eligible = len(pairs) - reducer.keep_recent_conversation_blocks
        if eligible <= 0:
            return None
        old_tokens = estimate(tuple(m for b in pairs[:eligible] for m in b.messages))
        if old_tokens <= 0:
            return None
        return choose_action(old_tokens, self.calls)


def choose_action(old_tokens: int, calls: int) -> Literal["compact", "defer"]:
    """Omit common recent inputs and final outputs. Assume a cold first call.

    This deliberately favors compaction by omitting JSON/template overhead.
    Subsequent calls pay a mix of cached and uncached input prices.
    """
    repeat = _REPEAT_HIT_FRACTION * _HIT + (1 - _REPEAT_HIT_FRACTION) * _MISS
    reads = _MISS + (calls - 1) * repeat
    hold = old_tokens * reads
    compact = old_tokens * _MISS + _EXPECTED_SUMMARY_TOKENS * (_OUTPUT + reads)
    return "defer" if hold < compact else "compact"
