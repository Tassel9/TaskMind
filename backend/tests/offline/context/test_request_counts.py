"""Verify request-local token counts against uncached estimates, including retries."""

import asyncio
from collections import Counter
from types import SimpleNamespace

import pytest
from tiktoken import Encoding

from app.context import (
    ContextManager,
    ContextSettings,
    ContextSummarizer,
    ConversationReducer,
    RollingConversationSummary,
    SummaryGenerationResult,
    TokenEstimator,
    tokens,
)
from app.context.reducers import conversation
from app.models.types import Message, ModelUsage, ToolCall, ToolDefinition


class Uncached(TokenEstimator):
    """Subclasses keep the unmodified estimation path."""


MODEL = {"provider": "deepseek", "model": "deepseek-flash"}
TEXT = "合成工具记录 12345 abc " * 120
TOOLS = (ToolDefinition(name="read", description="读取样本"),)


@pytest.fixture
def encodes(monkeypatch):
    calls = Counter()
    encode = Encoding.encode

    def count(self, text, **kwargs):
        calls[text] += 1
        return encode(self, text, **kwargs)

    monkeypatch.setattr(Encoding, "encode", count)
    return calls


@pytest.mark.parametrize("entries,chars", [(1, 100), (100, 5)])
def test_count_limits_fall_back_to_tokenizer(monkeypatch, encodes, entries, chars):
    monkeypatch.setattr(tokens, "_MAX_COUNT_ENTRIES", entries)
    monkeypatch.setattr(tokens, "_MAX_COUNT_CHARS", chars)
    original = TokenEstimator()
    local = tokens.request_estimator(original)
    for _ in range(2):
        local.estimate_text("first")
        local.estimate_text("other")
    assert encodes == {"first": 1, "other": 2}
    assert local.estimate_text("first") == original.estimate_text("first")
    assert encodes["first"] == 2


def test_custom_estimator_and_model_specific_counts(encodes):
    custom = Uncached()
    assert tokens.request_estimator(custom) is custom
    local = tokens.request_estimator(TokenEstimator(factors={"deepseek": 3.0}))
    base = local.estimate_text("first", model="a", provider="openai")
    for model in ("a", "b", "b"):
        assert (
            local.estimate_text("first", model=model, provider="deepseek") == 3 * base
        )
    assert encodes["first"] == 3


@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("boundary", ["trigger", "limit"])
async def test_complete_decisions_at_budget_boundaries(delta, boundary):
    messages = (Message(role="user", content=TEXT),)
    size = Uncached().estimate_request(messages, tools=TOOLS, **MODEL)
    limit = size + delta
    if boundary == "trigger":
        limit = (5 * limit + 3) // 4  # floor(0.8 * limit) == size + delta
    results = []
    for estimator in (Uncached(), TokenEstimator()):
        manager = ContextManager(
            estimator,
            context_settings=ContextSettings(
                _env_file=None,
                context_safety_margin_tokens=0,
                context_trigger_ratio=0.8,
                context_working_trigger_ratio=0.8,
            ),
        )
        manager.registry.register_override(**MODEL, context_window=limit + 100)
        decision = await manager.prepare(
            messages, tools=TOOLS, max_output_tokens=100, **MODEL
        )
        if boundary == "trigger":
            assert decision.requires_compaction == (delta <= 0)
        else:
            assert decision.exceeds_input_budget == (delta < 0)
        rechecked = manager.recheck_request(
            decision, messages=messages, tools=(), max_output_tokens=100
        )
        results.append((decision, rechecked))
    assert results[0] == results[1]


async def test_repeated_tool_projections_encode_identical_text_once(encodes):
    messages = []
    for i in range(6):
        call = ToolCall(id=str(i), name="read", arguments={"doc": i})
        messages.extend(
            (
                Message(role="assistant", tool_calls=(call,)),
                Message(role="tool", tool_call_id=call.id, content=TEXT),
            )
        )
    settings = ContextSettings(_env_file=None, context_preferred_input_tokens=1000)
    expected = await ContextManager(Uncached(), context_settings=settings).prepare(
        messages, history_count=len(messages), tools=TOOLS, **MODEL
    )
    assert expected.removed_tool_rounds > 0
    encodes.clear()
    manager = ContextManager(context_settings=settings)
    for n in (1, 2):
        actual = await manager.prepare(
            messages, history_count=len(messages), tools=TOOLS, **MODEL
        )
        assert actual == expected
        assert encodes[TEXT] == encodes[TOOLS[0].description] == n


def summary_manager(summarizer, estimator=None):
    return ContextManager(
        estimator,
        context_settings=ContextSettings(
            _env_file=None, context_preferred_input_tokens=200
        ),
        conversation_reducer=ConversationReducer(
            summarizer, keep_recent_conversation_blocks=0
        ),
    )


async def test_retry_with_new_text_has_identical_complete_decision(monkeypatch):
    class Retry(ContextSummarizer):
        async def summarize(self, *args, **kwargs):
            raise ValueError("malformed summary")

        async def retry_compact(self, *args, **kwargs):
            return SummaryGenerationResult(
                summary=RollingConversationSummary(current_objective="留存事实"),
                usage=ModelUsage(input_tokens=100, output_tokens=10, total_tokens=110),
            )

    monkeypatch.setattr(conversation, "time", SimpleNamespace(perf_counter=lambda: 1))
    messages = (Message(role="user", content=TEXT),)
    results = [
        await summary_manager(Retry(), e).prepare(messages, history_count=1, **MODEL)
        for e in (Uncached(), TokenEstimator())
    ]
    assert results[0] == results[1]
    assert results[0].summary_updated


async def test_overlapping_preparations_and_cancellation_are_isolated(encodes):
    started = asyncio.Event()

    class Blocked(ContextSummarizer):
        async def summarize(self, *args, **kwargs):
            started.set()
            await asyncio.Future()

    manager = summary_manager(Blocked())
    messages = (Message(role="user", content=TEXT),)
    task = asyncio.create_task(manager.prepare(messages, history_count=1, **MODEL))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        await manager.prepare(messages, history_count=0, **MODEL)
        assert encodes[TEXT] == 2
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await manager.prepare(messages, history_count=0, **MODEL)
    assert encodes[TEXT] == 3
