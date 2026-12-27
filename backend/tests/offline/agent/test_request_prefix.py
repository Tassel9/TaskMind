"""Prefix telemetry is separate from local decisions and provider-reported usage."""

import asyncio
from types import SimpleNamespace

import pytest

from app.agent.events import AgentEvent, AgentEventType, InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.context import ContextBudgetPolicy, ContextManager, ModelCapabilityRegistry
from app.models.prefix import PrefixTracker, observe_sdk_input
from app.models.providers import AnthropicAdapter, OpenAICompatibleAdapter
from app.models.types import (
    ApiStyle,
    Message,
    MessageRole,
    ModelRequest,
    ModelUsage,
    ToolCall,
    ToolDefinition,
)
from app.tools.registry import ToolRegistry
from tests.offline.agent.test_agent_runtime import (
    DeterministicTokenEstimator,
    SizedEchoTool,
    fake_registry,
    model_response,
)
from tests.offline.models.test_model_adapters import (
    AsyncStream,
    FakeAnthropicMessageStream,
    FakeOpenAIClient,
    FakeStreamingAnthropicClient,
    capture_deltas,
    provider_config,
)


@pytest.mark.parametrize("reuse", [True, False])
async def test_tool_pressure_rewrites_prefix_below_soft_limit(reuse: bool) -> None:
    tools = ToolRegistry()
    responses = []
    for index in range(3):
        name = f"echo_{index}"
        tools.register(SizedEchoTool(name, str(index) * 4600))
        responses.append(
            model_response(tool_calls=(ToolCall(id=f"call-{index}", name=name),))
        )
    usage = ModelUsage(input_tokens=8100, cached_input_tokens=500)
    registry, adapter = fake_registry(
        [*responses, model_response(content="ok", usage=usage)]
    )
    caps = ModelCapabilityRegistry()
    caps.register_override(
        "fake", "fake-model", context_window=1_048_576, max_output_tokens=512
    )
    manager = ContextManager(
        estimator=DeterministicTokenEstimator(),
        registry=caps,
        budget_policy=ContextBudgetPolicy(),
    )
    events = InMemoryEventHandler()
    result = await AgentRuntime(
        registry,
        tools,
        provider="fake",
        max_output_tokens=512,
        context_manager=manager,
        prefix_reuse_enabled=reuse,
    ).run("go", event_handler=events)
    assert result.ok
    starts = [e for e in events.events if e.type == AgentEventType.MODEL_STARTED]
    ends = [e for e in events.events if e.type == AgentEventType.MODEL_COMPLETED]
    assert len(starts) == len(ends) == len(adapter.requests) == 4
    assert starts[0].context_triggers == ()
    assert ends[0].request_prefix.preserved is None
    assert ends[1].request_prefix.preserved is True
    assert ends[1].usage.cached_input_tokens is None
    assert starts[3].prefix_decision == ("defer" if reuse else "compact")
    assert starts[3].context_triggers == ("tool_budget",)
    assert starts[3].cache_prefix_reused is False
    assert starts[3].removed_tool_rounds == 1
    assert ends[3].usage == usage
    stats = ends[3].request_prefix
    assert stats.source == "model_request"
    assert stats.preserved is stats.messages_preserved is False
    assert stats.common_messages == len(adapter.requests[0].messages)
    assert stats.previous_messages == len(adapter.requests[2].messages)
    assert stats.current_messages == len(adapter.requests[3].messages)
    assert stats.tools_changed is False
    assert AgentEvent.model_validate_json(ends[3].model_dump_json()) == ends[3]
    legacy = AgentEvent.model_validate({"run_id": "old", "type": "model_started"})
    assert legacy.context_triggers is legacy.request_prefix is None


async def test_chat_schema_order_is_visible_and_snapshot_has_no_content() -> None:
    client = FakeOpenAIClient(chat_result=AsyncStream([]))
    adapter = OpenAICompatibleAdapter(
        provider_config("deepseek", ApiStyle.CHAT_COMPLETIONS, "deepseek-flash"),
        client=client,
    )
    tracker = PrefixTracker()
    msg = Message(role=MessageRole.USER, content="secret content")
    for keys in [("a", "b"), ("b", "a")]:
        tool = ToolDefinition(
            name="private_tool", parameters={"properties": dict.fromkeys(keys, {})}
        )
        request = ModelRequest(messages=(msg,), tools=(tool,))
        with tracker.track(request):
            await adapter.complete_stream(request, on_text_delta=capture_deltas([]))
        assert client.chat.completions.kwargs["messages"][0]["content"] == msg.content
    stats = tracker.observation
    assert stats.source == "chat_completions"
    assert stats.common_messages == 1
    assert stats.messages_preserved is True
    assert stats.tools_changed is True
    assert stats.preserved is False
    assert "private_tool" not in stats.model_dump_json()
    assert msg.content not in stats.model_dump_json()


async def test_sdk_representation_for_responses_and_anthropic() -> None:
    tracker = PrefixTracker()
    final = SimpleNamespace(
        id="id", model="gpt-test", output_text="done", output=[], status="completed"
    )
    responses = OpenAICompatibleAdapter(
        provider_config("openai", ApiStyle.RESPONSES, "gpt-test"),
        client=FakeOpenAIClient(
            responses_result=AsyncStream(
                [SimpleNamespace(type="response.completed", response=final)]
            )
        ),
    )
    request = ModelRequest(
        messages=(
            Message(
                role=MessageRole.ASSISTANT,
                content="hi",
                tool_calls=(ToolCall(id="c", name="echo"),),
            ),
        )
    )
    with tracker.track(request):
        await responses.complete_stream(request, on_text_delta=capture_deltas([]))
    assert tracker.observation.source == "responses"
    assert tracker.observation.current_messages == 2
    final = SimpleNamespace(
        id="id", model="claude-test", content=[], stop_reason="end_turn", usage=None
    )
    anthropic = AnthropicAdapter(
        provider_config("anthropic", ApiStyle.ANTHROPIC_MESSAGES, "claude-test"),
        client=FakeStreamingAnthropicClient(FakeAnthropicMessageStream([], final)),
    )
    for system in ("before", "after"):
        request = ModelRequest(
            messages=(
                Message(role=MessageRole.SYSTEM, content=system),
                Message(role=MessageRole.USER, content="same"),
            )
        )
        with tracker.track(request):
            await anthropic.complete_stream(request, on_text_delta=capture_deltas([]))
    assert tracker.observation.source == "anthropic_messages"
    assert tracker.observation.common_messages == 1
    assert tracker.observation.system_changed is True
    assert tracker.observation.preserved is False


async def test_parallel_runs_retries_and_bad_metadata_do_not_mix_snapshots() -> None:
    async def run(text: str) -> None:
        tracker = PrefixTracker()
        request = ModelRequest(messages=(Message(role=MessageRole.USER, content=text),))
        payload = {"messages": [{"content": text}]}
        with tracker.track(request):
            await asyncio.sleep(0)
            observe_sdk_input(request, ApiStyle.CHAT_COMPLETIONS, payload)
        assert tracker.observation.previous_messages is None
        with tracker.track(request):
            observe_sdk_input(request, ApiStyle.CHAT_COMPLETIONS, {"messages": []})
            await asyncio.sleep(0)
            observe_sdk_input(request, ApiStyle.CHAT_COMPLETIONS, payload)
        assert tracker.observation.preserved
        with tracker.track(request):
            observe_sdk_input(
                request, ApiStyle.CHAT_COMPLETIONS, {"messages": [object()]}
            )
        assert tracker.observation is None

    await asyncio.gather(run("first"), run("second"))
