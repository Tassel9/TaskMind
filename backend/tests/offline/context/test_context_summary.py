"""第二层滚动摘要的离线测试。"""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from pydantic import SecretStr

from app.context import (
    ContextManager,
    ContextSettings,
    ContextSummarizer,
    ConversationReducer,
    ConversationSummaryState,
    ModelCapabilityRegistry,
    ModelContextSummarizer,
    RollingConversationSummary,
    SQLiteConversationSummaryStore,
    SummaryGenerationResult,
    build_summary_candidate,
)
from app.conversation import SQLiteConversationStore
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings, ProviderConfig
from app.models.registry import ModelAdapterRegistry
from app.models.types import (
    ApiStyle,
    Message,
    MessageRole,
    ModelRequest,
    ModelResponse,
    ModelUsage,
    ToolCall,
)


class FakeSummarizer(ContextSummarizer):
    """记录摘要输入并返回固定的短摘要。"""

    provider_hint = "fake-summary"
    model_hint = "summary-small"

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[
            tuple[RollingConversationSummary | None, tuple[Message, ...]]
        ] = []

    async def summarize(
        self,
        previous_summary: RollingConversationSummary | None,
        messages: Sequence[Message],
        *,
        max_output_tokens: int | None = None,
    ) -> SummaryGenerationResult:
        self.calls.append((previous_summary, tuple(messages)))
        if self.error is not None:
            raise self.error
        return SummaryGenerationResult(
            summary=RollingConversationSummary(
                current_objective="继续完成当前任务",
                key_decisions=("使用滚动摘要",),
            ),
            usage=ModelUsage(input_tokens=30, output_tokens=10, total_tokens=40),
        )


class SummaryModelAdapter(ModelAdapter):
    """只用于验证模型摘要请求结构的离线适配器。"""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        contents: list[str | None] | None = None,
    ) -> None:
        super().__init__(config)
        self.requests: list[ModelRequest] = []
        self.contents = contents or [
            (
                '{"current_objective":"完成测试","user_constraints":[], '
                '"key_decisions":[],"completed_work":[],"current_state":[], '
                '"pending_work":[],"important_facts":[]}'
            )
        ]

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        content = self.contents.pop(0)
        return ModelResponse(
            id="summary-response",
            provider="fake",
            model="fake-model",
            message=Message(
                role=MessageRole.ASSISTANT,
                content=content,
            ),
            usage=ModelUsage(input_tokens=11, output_tokens=4, total_tokens=15),
        )

    async def close(self) -> None:
        pass


class LongThenShortSummarizer(ContextSummarizer):
    """第一次返回更长摘要，重试时返回短摘要。"""

    def __init__(self) -> None:
        self.initial_calls = 0
        self.retry_calls = 0
        self.retry_reason: str | None = None

    async def summarize(
        self,
        previous_summary: RollingConversationSummary | None,
        messages: Sequence[Message],
        *,
        max_output_tokens: int | None = None,
    ) -> SummaryGenerationResult:
        self.initial_calls += 1
        return SummaryGenerationResult(
            summary=RollingConversationSummary(current_objective="长" * 5_000),
            usage=ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        )

    async def retry_compact(
        self,
        previous_summary: RollingConversationSummary | None,
        messages: Sequence[Message],
        *,
        reason: str,
        max_output_tokens: int | None = None,
    ) -> SummaryGenerationResult:
        self.retry_calls += 1
        self.retry_reason = reason
        return SummaryGenerationResult(
            summary=RollingConversationSummary(current_objective="短目标"),
            usage=ModelUsage(input_tokens=8, output_tokens=2, total_tokens=10),
        )


def _history(rounds: int) -> tuple[Message, ...]:
    messages = [Message(role=MessageRole.SYSTEM, content="主系统提示")]
    for index in range(rounds):
        messages.extend(
            (
                Message(
                    role=MessageRole.USER,
                    content=f"旧问题 {index} " + "问" * 80,
                ),
                Message(
                    role=MessageRole.ASSISTANT,
                    content=f"旧回答 {index} " + "答" * 80,
                ),
            )
        )
    return tuple(messages)


def _estimate(messages: tuple[Message, ...]) -> int:
    return sum(20 + len(message.content or "") for message in messages)


def _tool_round(call_id: str) -> tuple[Message, Message]:
    return (
        Message(
            role=MessageRole.ASSISTANT,
            tool_calls=(
                ToolCall(id=call_id, name="read_file", arguments={"path": "x"}),
            ),
        ),
        Message(
            role=MessageRole.TOOL,
            content=f"工具结果 {call_id}",
            tool_call_id=call_id,
        ),
    )


@pytest.mark.asyncio
async def test_context_below_trigger_does_not_call_summarizer() -> None:
    summarizer = FakeSummarizer()
    messages = (
        Message(role=MessageRole.USER, content="短问题"),
        Message(role=MessageRole.ASSISTANT, content="短回答"),
    )

    decision = await ContextManager(
        conversation_reducer=ConversationReducer(summarizer),
    ).prepare(messages, history_count=len(messages))

    assert decision.messages == messages
    assert decision.summary_updated is False
    assert summarizer.calls == []


@pytest.mark.asyncio
async def test_conversation_block_limit_triggers_summary_below_token_line() -> None:
    history = _history(3)
    current = (Message(role=MessageRole.USER, content="继续"),)
    summarizer = FakeSummarizer()
    manager = ContextManager(
        context_settings=ContextSettings(
            _env_file=None,
            context_preferred_input_tokens=100_000,
            context_max_unsummarized_conversation_blocks=2,
        ),
        conversation_reducer=ConversationReducer(
            summarizer,
            keep_recent_conversation_blocks=1,
            keep_recent_tool_rounds=0,
        ),
    )

    decision = await manager.prepare(
        (*history, *current),
        history_count=len(history),
    )

    assert decision.original_estimated_input_tokens < decision.trigger_tokens
    assert decision.conversation_block_triggered is True
    assert decision.unsummarized_conversation_blocks == 3
    assert decision.summary_updated is True
    assert decision.summary_state is not None
    assert len(summarizer.calls) == 1


@pytest.mark.asyncio
async def test_summary_watermark_prevents_resummarizing_same_history() -> None:
    history = _history(3)
    current = (Message(role=MessageRole.USER, content="继续"),)
    summarizer = FakeSummarizer()
    settings = ContextSettings(
        _env_file=None,
        context_preferred_input_tokens=100_000,
        context_max_unsummarized_conversation_blocks=2,
    )
    manager = ContextManager(
        context_settings=settings,
        conversation_reducer=ConversationReducer(
            summarizer,
            keep_recent_conversation_blocks=1,
            keep_recent_tool_rounds=0,
        ),
    )
    first = await manager.prepare(
        (*history, *current),
        history_count=len(history),
    )

    second = await manager.prepare(
        (*history, *current),
        history_count=len(history),
        summary_state=first.summary_state,
    )

    assert first.summary_state is not None
    assert second.summary_updated is False
    assert second.unsummarized_conversation_blocks == 1
    assert len(summarizer.calls) == 1


@pytest.mark.asyncio
async def test_conversation_reducer_summarizes_old_prefix_and_keeps_recent() -> None:
    history = _history(6)
    current = (Message(role=MessageRole.USER, content="当前问题"),)
    prepared = (*history, *current)
    summarizer = FakeSummarizer()

    result = await ConversationReducer(
        summarizer,
        keep_recent_conversation_blocks=2,
        keep_recent_tool_rounds=0,
    ).reduce(
        raw_history=history,
        prepared_messages=prepared,
        current_messages=current,
        previous_state=None,
        initial_estimated_input_tokens=_estimate(prepared),
        target_tokens=700,
        estimate=_estimate,
    )

    assert result.error is None
    assert result.summary_state is not None
    assert result.summary_state.covered_message_count == 9
    assert result.summarized_conversation_blocks == 4
    assert result.summary_usage.total_tokens == 40
    assert result.summary_provider == "fake-summary"
    assert result.summary_model == "summary-small"
    assert result.summary_duration_ms is not None
    assert result.summary_duration_ms >= 0
    assert result.messages[0] == history[0]
    assert result.messages[-5:] == (*history[-4:], *current)
    assert result.messages[1].name == "taskmind_rolling_summary"
    assert len(summarizer.calls[0][1]) == 8


@pytest.mark.asyncio
async def test_stale_tool_rounds_do_not_block_later_summary() -> None:
    stale_tools = (*_tool_round("old-1"), *_tool_round("old-2"))
    conversations = _history(7)[1:]
    history = (
        Message(role=MessageRole.SYSTEM, content="主系统提示"),
        *stale_tools,
        *conversations,
    )
    current = (Message(role=MessageRole.USER, content="当前问题"),)
    prepared = (*history, *current)
    summarizer = FakeSummarizer()

    result = await ConversationReducer(
        summarizer,
        keep_recent_conversation_blocks=4,
        keep_recent_tool_rounds=2,
    ).reduce(
        raw_history=history,
        prepared_messages=prepared,
        current_messages=current,
        previous_state=None,
        initial_estimated_input_tokens=_estimate(prepared),
        target_tokens=100,
        estimate=_estimate,
    )

    assert result.error is None
    assert result.summary_state is not None
    assert result.summarized_conversation_blocks == 3
    assert result.summary_state.covered_message_count == 11
    assert all(
        message.tool_call_id not in {"old-1", "old-2"}
        for message in result.messages
    )
    assert all(not message.tool_calls for message in result.messages)
    assert result.messages[-9:] == (*conversations[-8:], *current)


@pytest.mark.asyncio
async def test_tool_rounds_inside_recent_conversation_region_remain_protected() -> None:
    older = _history(4)
    recent_tool = _tool_round("recent")
    recent_conversation = (
        Message(role=MessageRole.ASSISTANT, content="工具后的结论"),
        Message(role=MessageRole.USER, content="继续追问"),
        Message(role=MessageRole.ASSISTANT, content="继续回答"),
    )
    history = (*older, *recent_tool, *recent_conversation)
    current = (Message(role=MessageRole.USER, content="当前问题"),)
    prepared = (*history, *current)
    summarizer = FakeSummarizer()

    result = await ConversationReducer(
        summarizer,
        keep_recent_conversation_blocks=2,
        keep_recent_tool_rounds=1,
    ).reduce(
        raw_history=history,
        prepared_messages=prepared,
        current_messages=current,
        previous_state=None,
        initial_estimated_input_tokens=_estimate(prepared),
        target_tokens=100,
        estimate=_estimate,
    )

    assert result.summary_state is not None
    assert any(
        message.tool_calls and message.tool_calls[0].id == "recent"
        for message in result.messages
    )
    assert any(message.tool_call_id == "recent" for message in result.messages)


@pytest.mark.asyncio
async def test_summary_failure_never_removes_original_messages() -> None:
    history = _history(5)
    current = (Message(role=MessageRole.USER, content="继续"),)
    prepared = (*history, *current)
    summarizer = FakeSummarizer(error=RuntimeError("模型不可用"))

    result = await ConversationReducer(
        summarizer,
        keep_recent_conversation_blocks=1,
        keep_recent_tool_rounds=0,
    ).reduce(
        raw_history=history,
        prepared_messages=prepared,
        current_messages=current,
        previous_state=None,
        initial_estimated_input_tokens=_estimate(prepared),
        target_tokens=100,
        estimate=_estimate,
    )

    assert result.messages == prepared
    assert result.summary_state is None
    assert result.error == "RuntimeError: 模型不可用"
    assert len(summarizer.calls) == 2


@pytest.mark.asyncio
async def test_rolling_summary_uses_previous_summary_and_advances_coverage() -> None:
    history = _history(7)
    previous = ConversationSummaryState(
        summary=RollingConversationSummary(current_objective="旧目标"),
        covered_message_count=5,
    )
    current = (Message(role=MessageRole.USER, content="新输入"),)
    candidate, _ = build_summary_candidate(history, current, previous)
    summarizer = FakeSummarizer()

    result = await ConversationReducer(
        summarizer,
        keep_recent_conversation_blocks=2,
        keep_recent_tool_rounds=0,
    ).reduce(
        raw_history=history,
        prepared_messages=candidate,
        current_messages=current,
        previous_state=previous,
        initial_estimated_input_tokens=_estimate(candidate),
        target_tokens=100,
        estimate=_estimate,
    )

    assert summarizer.calls[0][0] == previous.summary
    assert result.summary_state is not None
    assert result.summary_state.covered_message_count > previous.covered_message_count
    summary_messages = [
        message
        for message in result.messages
        if message.name == "taskmind_rolling_summary"
    ]
    assert len(summary_messages) == 1


@pytest.mark.asyncio
async def test_sqlite_summary_store_round_trip(tmp_path) -> None:
    database_path = tmp_path / "taskmind.db"
    conversation_store = SQLiteConversationStore(database_path)
    await conversation_store.initialize()
    conversation = await conversation_store.create()
    store = SQLiteConversationSummaryStore(database_path)
    await store.initialize()
    state = ConversationSummaryState(
        summary=RollingConversationSummary(
            current_objective="测试持久化",
            pending_work=("继续运行",),
        ),
        covered_message_count=12,
    )

    await store.save(conversation.id, state)

    assert await store.load(conversation.id) == state
    assert await store.delete(conversation.id) is True
    assert await store.load(conversation.id) is None

    await store.save(conversation.id, state)
    await conversation_store.delete(conversation.id)
    assert await store.load(conversation.id) is None


@pytest.mark.asyncio
async def test_model_summarizer_requests_strict_json_without_tools() -> None:
    config = ProviderConfig(
        provider="fake",
        model="fake-model",
        api_key=SecretStr("offline-key"),
        api_style=ApiStyle.CHAT_COMPLETIONS,
    )
    adapter = SummaryModelAdapter(config)
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    registry.register("fake", lambda _: adapter, config=config)
    summarizer = ModelContextSummarizer(registry, provider="fake")

    result = await summarizer.summarize(
        None,
        (Message(role=MessageRole.USER, content="请完成测试"),),
    )

    assert result.summary.current_objective == "完成测试"
    assert result.usage.total_tokens == 15
    assert adapter.requests[0].tools == ()
    assert adapter.requests[0].messages[0].role is MessageRole.SYSTEM


@pytest.mark.asyncio
async def test_invalid_model_summary_retries_once_and_counts_usage() -> None:
    config = ProviderConfig(
        provider="fake",
        model="fake-model",
        api_key=SecretStr("offline-key"),
        api_style=ApiStyle.CHAT_COMPLETIONS,
    )
    too_many_entries = (
        '{"current_objective":"目标","user_constraints":'
        '["1","2","3","4","5","6","7","8","9"],"key_decisions":[],'
        '"completed_work":[],"current_state":[],"pending_work":[],'
        '"important_facts":[]}'
    )
    valid = (
        '{"current_objective":"短目标","user_constraints":[],'
        '"key_decisions":[],"completed_work":[],"current_state":[],'
        '"pending_work":[],"important_facts":[]}'
    )
    adapter = SummaryModelAdapter(
        config,
        contents=[too_many_entries, valid],
    )
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    registry.register("fake", lambda _: adapter, config=config)
    history = _history(5)
    current = (Message(role=MessageRole.USER, content="继续"),)

    result = await ConversationReducer(
        ModelContextSummarizer(registry, provider="fake"),
        keep_recent_conversation_blocks=1,
        keep_recent_tool_rounds=0,
    ).reduce(
        raw_history=history,
        prepared_messages=(*history, *current),
        current_messages=current,
        previous_state=None,
        initial_estimated_input_tokens=_estimate((*history, *current)),
        target_tokens=100,
        estimate=_estimate,
    )

    assert result.error is None
    assert result.summary_state is not None
    assert result.summary_state.summary.current_objective == "短目标"
    assert result.summary_usage.total_tokens == 30
    assert result.summary_usage.model_calls == 2
    assert len(adapter.requests) == 2
    assert "唯一重试机会" in (adapter.requests[1].messages[0].content or "")
    schema_text = adapter.requests[0].messages[1].content or ""
    assert '"maxItems":8' in schema_text
    assert '"maxLength":80' in schema_text


@pytest.mark.asyncio
async def test_summary_that_does_not_reduce_retries_once() -> None:
    history = _history(5)
    current = (Message(role=MessageRole.USER, content="继续"),)
    prepared = (*history, *current)
    summarizer = LongThenShortSummarizer()

    result = await ConversationReducer(
        summarizer,
        keep_recent_conversation_blocks=1,
        keep_recent_tool_rounds=0,
    ).reduce(
        raw_history=history,
        prepared_messages=prepared,
        current_messages=current,
        previous_state=None,
        initial_estimated_input_tokens=_estimate(prepared),
        target_tokens=100,
        estimate=_estimate,
    )

    assert result.error is None
    assert result.summary_state is not None
    assert summarizer.initial_calls == 1
    assert summarizer.retry_calls == 1
    assert summarizer.retry_reason == (
        "generated summary did not reduce the request context"
    )
    assert result.summary_usage.total_tokens == 25
    assert result.summary_usage.model_calls == 2


class _LengthEstimator:
    def estimate_request(self, messages, **kwargs) -> int:
        return _estimate(tuple(messages))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headroom", "retry_length", "selected_length", "calls"),
    [
        (10, 10, 80, 1),  # 超软目标，已在硬预算内
        (0, 10, 80, 1),  # 恰好达到硬上限
        (-50, 10, 10, 2),  # 第二次可以放下
        (-50, 60, 60, 2),  # 两次都超，保留较短的一次
        (-50, 120, 80, 2),  # 重试更长
        (-50, None, 80, 2),  # 重试无效，保留第一份及两次用量
        (-100, 10, 80, 1),  # 固定内容能放下，空摘要模板也放不下
        (-400, 10, 80, 1),  # 保留消息本身超限
    ],
)
async def test_summary_retry_obeys_hard_input_budget(
    headroom: int, retry_length: int | None, selected_length: int, calls: int
) -> None:
    def summary(length: int) -> RollingConversationSummary:
        return RollingConversationSummary(
            current_objective="a" * length, user_constraints=("Python",)
        )

    history = (*_history(5), *_tool_round("latest"))
    current = Message(role=MessageRole.USER, content="保留本轮约束，仅使用 Python")
    original = (*history, current)
    original_copy = tuple(message.model_copy(deep=True) for message in original)
    retained = (*history[-4:], current)
    first = (history[0], summary(80).to_message(), *retained)
    budget = _estimate(first) + headroom
    capabilities = ModelCapabilityRegistry()
    capabilities.register_override(
        "fake", "fake-model", context_window=budget + 612, max_output_tokens=512
    )
    config = ProviderConfig(
        provider="fake",
        model="fake-model",
        api_key=SecretStr("offline-key"),
        api_style=ApiStyle.CHAT_COMPLETIONS,
    )
    adapter = SummaryModelAdapter(
        config,
        contents=[
            summary(80).model_dump_json(),
            summary(retry_length).model_dump_json() if retry_length else None,
        ],
    )
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    registry.register("fake", lambda _: adapter, config=config)
    manager = ContextManager(
        estimator=_LengthEstimator(),
        registry=capabilities,
        context_settings=ContextSettings(
            _env_file=None, context_safety_margin_tokens=100
        ),
        conversation_reducer=ConversationReducer(
            ModelContextSummarizer(registry, provider="fake"),
            keep_recent_conversation_blocks=1,
        ),
    )
    decision = await manager.prepare(
        original, history_count=len(history), provider="fake", model="fake-model"
    )

    expected = (history[0], summary(selected_length).to_message(), *retained)
    assert original == original_copy
    assert decision.messages == expected
    assert decision.input_budget == budget
    assert decision.exceeds_input_budget is (_estimate(expected) > budget)
    assert not decision.reached_target
    assert decision.summary_state is not None
    assert decision.summary_state.covered_message_count == len(history) - 4
    assert len(adapter.requests) == decision.summary_usage.model_calls == calls
    assert decision.summary_usage.total_tokens == 15 * calls
    if calls == 2:
        assert str(budget) in adapter.requests[1].messages[0].content
        assert adapter.requests[0].messages[1] == adapter.requests[1].messages[1]
    if retry_length is None:
        assert "empty content" in decision.summary_error


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["over_budget", "no_reduction", "invalid"])
async def test_run_limit_blocks_summary_retry(outcome: str) -> None:
    history = _history(5)
    current = (Message(role=MessageRole.USER, content="继续"),)
    prepared = (*history, *current)
    config = ProviderConfig(
        provider="fake",
        model="fake-model",
        api_key=SecretStr("offline-key"),
        api_style=ApiStyle.CHAT_COMPLETIONS,
    )
    summary = RollingConversationSummary(
        current_objective="a" * 150,
        completed_work=(
            tuple(str(i) + "b" * 75 for i in range(8))
            if outcome == "no_reduction"
            else ()
        ),
    )
    adapter = SummaryModelAdapter(
        config, contents=[summary.model_dump_json() if outcome != "invalid" else None]
    )
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    registry.register("fake", lambda _: adapter, config=config)
    result = await ConversationReducer(
        ModelContextSummarizer(registry, provider="fake"),
        keep_recent_conversation_blocks=1,
    ).reduce(
        raw_history=history,
        prepared_messages=prepared,
        current_messages=current,
        previous_state=None,
        initial_estimated_input_tokens=_estimate(prepared),
        target_tokens=200,
        input_budget=520,
        estimate=_estimate,
        can_retry_summary=lambda usage: usage.model_calls < 1,
    )

    assert len(adapter.requests) == result.summary_usage.model_calls == 1
    assert result.summary_usage.total_tokens == 15
    assert result.estimated_input_tokens > 520
    if outcome == "over_budget":
        assert result.summary_state is not None
        assert result.messages[-3:] == prepared[-3:]
    else:
        assert result.summary_state is None
        assert result.messages == prepared
