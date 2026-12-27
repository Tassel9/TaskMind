"""Forecasting may affect a soft limit only, never safety or the usage ledger."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.context import (
    ContextManager,
    ContextSettings,
    ConversationReducer,
    ModelContextSummarizer,
)
from app.context.budget import ContextBudgetPolicy
from app.context.cost import FlashCostWindow, choose_action
from app.context.summary import (
    ConversationSummaryState,
    RollingConversationSummary,
    SummaryGenerationResult,
)
from app.models.types import ApiStyle, Message, MessageRole

FLASH = "deepseek-flash"
HOST = "https://api.deepseek.com"
USER = Message(role=MessageRole.USER, content="question")
PAIR = (USER, Message(role=MessageRole.ASSISTANT, content="answer"))


def setup_price(*, host=HOST, model=FLASH, enabled=True, calls=1, room=200_000):
    adapter = SimpleNamespace(
        provider="deepseek",
        default_model=FLASH,
        config=SimpleNamespace(api_style=ApiStyle.CHAT_COMPLETIONS, base_url=host),
    )
    registry = SimpleNamespace(get=lambda _: adapter)
    summary = ModelContextSummarizer(registry, provider="deepseek", model=model)
    summary.summarize = AsyncMock(
        return_value=SummaryGenerationResult(
            summary=RollingConversationSummary(current_objective="short")
        )
    )
    reducer = ConversationReducer(summary)
    manager = ContextManager(
        conversation_reducer=reducer,
        context_settings=ContextSettings(
            _env_file=None, context_flash_cost_enabled=enabled
        ),
    )
    return manager, reducer, summary, FlashCostWindow(adapter, room, calls)


def action(prepared=51_200, history=PAIR * 5, current=(USER,), **kw):
    manager, reducer, _, window = setup_price(**kw)
    budget = ContextBudgetPolicy().compute(
        manager.registry.lookup("deepseek", FLASH), max_output_tokens=2000
    )
    return window.decide(
        provider="deepseek",
        model=FLASH,
        reducer=reducer,
        history=history,
        current=current,
        prepared=prepared,
        budget=budget,
        estimate=lambda ms: 10_000 * len(ms),
    )


def test_cost_thresholds_and_horizon():
    assert action(51_199) is None
    assert action(51_200) == action(51_201) == action(127_999) == "defer"
    assert action(128_000) is None
    assert action(room=53_200) is None
    assert action(calls=3) == "compact"
    assert choose_action(2_000, 3) == "defer"
    assert action(history=PAIR * 4) is None
    assert action(history=(USER,) + PAIR * 5) is None
    assert action(current=PAIR) is None
    assert action(host="https://internal.invalid") is None
    assert action(host=None) is None
    assert action(model="alternate") is None


@pytest.mark.parametrize(
    "enabled,n,prior,forced,calls,expected",
    [
        (True, 30, False, False, 1, "defer"),
        (True, 30, False, False, 3, "compact"),
        (True, 31, False, False, 1, None),
        (False, 30, False, False, 1, None),
        (True, 30, True, False, 1, None),
        (True, 30, False, True, 1, None),
    ],
)
async def test_cost_gates_and_coverage(enabled, n, prior, forced, calls, expected):
    manager, _, summary, window = setup_price(enabled=enabled, calls=calls)
    big = USER.model_copy(update={"content": " word" * 1500})
    history = (big, PAIR[1]) * n
    state = (
        ConversationSummaryState(
            summary=RollingConversationSummary(current_objective="prior"),
            covered_message_count=2,
        )
        if prior
        else None
    )
    decision = await manager.prepare(
        (*history, USER),
        history_count=len(history),
        model=FLASH,
        provider="deepseek",
        max_output_tokens=2000,
        cost_window=window,
        summary_state=state,
        compaction_target_tokens=51000 if forced else None,
    )
    assert decision.soft_limit_triggered
    assert decision.context_cost_action == expected
    if expected == "defer":
        assert not decision.summary_updated
        assert decision.summary_state is None
        assert decision.messages == (*history, USER)
        summary.summarize.assert_not_awaited()
    else:
        assert decision.summary_updated
        assert decision.summary_state.covered_message_count == (n - 4) * 2
        summary.summarize.assert_awaited_once()
