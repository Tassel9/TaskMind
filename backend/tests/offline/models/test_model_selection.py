"""Verify reasoning controls at the SDK's outgoing JSON boundary, offline."""

import json

import httpx
import pytest
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

from app.agent.events import InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.context import TokenEstimator
from app.models.config import ModelSettings
from app.models.providers import AnthropicAdapter, OpenAICompatibleAdapter
from app.models.registry import ModelAdapterRegistry
from app.models.replay import remember, tool_replays
from app.models.selection import ModelSelection, model_options, select_model
from app.models.types import ApiStyle, Message, MessageRole, ModelRequest, ToolCall
from app.tools.registry import ToolRegistry
from tests.offline.agent.test_agent_runtime import CountingTool, model_response
from tests.offline.models.test_model_adapters import provider_config

CHAT = ApiStyle.CHAT_COMPLETIONS
RESPONSES = ApiStyle.RESPONSES
MESSAGES = ApiStyle.ANTHROPIC_MESSAGES


@pytest.mark.parametrize(
    ("provider", "style", "model", "effort", "expected"),
    [
        (
            "deepseek",
            CHAT,
            "deepseek-flash",
            "low",
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
        ),
        (
            "deepseek",
            CHAT,
            "deepseek-v4-pro",
            "max",
            {"thinking": {"type": "enabled"}, "reasoning_effort": "max"},
        ),
        ("deepseek", CHAT, "deepseek-flash", "off", {"thinking": {"type": "disabled"}}),
        (
            "deepseek",
            RESPONSES,
            "deepseek-flash",
            "high",
            {"reasoning": {"effort": "high"}},
        ),
        (
            "qwen",
            CHAT,
            "qwen3.7-plus",
            "medium",
            {"enable_thinking": True, "thinking_budget": 4096},
        ),
        ("qwen", CHAT, "qwen3.7-plus", "off", {"enable_thinking": False}),
        ("qwen", CHAT, "qwen4-max", "xhigh", {"reasoning_effort": "xhigh"}),
        (
            "openai",
            CHAT,
            "gpt-5.4",
            "high",
            {"reasoning_effort": "high", "max_completion_tokens": 1024},
        ),
        ("openai", RESPONSES, "gpt-5.4-mini", "off", {"reasoning": {"effort": "none"}}),
        (
            "anthropic",
            MESSAGES,
            "claude-opus-4-6",
            "max",
            {"thinking": {"type": "adaptive"}, "output_config": {"effort": "max"}},
        ),
        (
            "anthropic",
            MESSAGES,
            "claude-sonnet-4-6",
            "off",
            {"thinking": {"type": "disabled"}},
        ),
        ("openai", CHAT, "custom/local", None, {}),
    ],
)
async def test_wire_parameters(provider, style, model, effort, expected):
    sent = []

    def transport(http_request):
        sent.append(json.loads(http_request.content))
        result = {
            CHAT: {
                "choices": [
                    {
                        "message": {"content": "ok", "role": "assistant"},
                        "finish_reason": "stop",
                        "index": 0,
                    }
                ]
            },
            RESPONSES: {"output": [], "status": "completed"},
            MESSAGES: {
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
            },
        }[style]
        return httpx.Response(200, json={"id": "offline", "model": model, **result})

    config = provider_config(provider, style, "original")
    selection = ModelSelection(provider=provider, model=model, reasoning_effort=effort)
    sdk = AsyncAnthropic if style == MESSAGES else AsyncOpenAI
    adapter = AnthropicAdapter if style == MESSAGES else OpenAICompatibleAdapter
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        client = sdk(
            api_key="offline", base_url="https://mock.invalid", http_client=http
        )
        await adapter(config, client=client).complete(
            ModelRequest(
                messages=(Message(role=MessageRole.USER, content="test"),),
                model=selection.model,
                max_output_tokens=1024,
                extra_body=selection.extra_body(style),
            )
        )
    (body,) = sent
    assert body["model"] == model
    assert all(body[k] == value for k, value in expected.items())
    controls = {
        "reasoning_effort",
        "thinking",
        "output_config",
        "reasoning",
        "enable_thinking",
        "thinking_budget",
    }
    assert body.keys() & controls == expected.keys() & controls


def test_private_endpoint_keeps_custom_name_and_no_guessed_controls():
    config = provider_config("deepseek", CHAT, "my/local-deployment")
    config.base_url = "http://localhost:8000/v1"
    assert model_options(config) == (config.model,)
    selection = ModelSelection(provider=config.provider, model=config.model)
    assert selection.efforts(CHAT) == () and selection.extra_body(CHAT) == {}
    with pytest.raises(ValueError):
        selection.model_copy(update={"reasoning_effort": "low"}).extra_body(CHAT)


@pytest.mark.parametrize("effort", [None, "low"])
@pytest.mark.parametrize(("provider", "model"), [
    ("deepseek", "deepseek-v4-pro"),
    ("local-deepseek", "deepseek-v4.1-flash-1214"),
])
async def test_deepseek_tool_replay_is_ephemeral_and_missing_from_events(
    effort, provider, model,
):
    sent = []

    def transport(request):
        sent.append(json.loads(request.content))
        call = {
            "id": "1",
            "index": 0,
            "type": "function",
            "function": {"name": "count", "arguments": '{"value":3}'},
        }
        delta = (
            {"reasoning_content": "private", "tool_calls": [call]}
            if len(sent) == 1
            else {"content": "ok"}
        )
        data = {
            "id": "1",
            "model": model,
            "choices": [{"index": 0, "delta": delta}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 2, "total_tokens": 22},
        }
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n",
        )

    config = provider_config(
        provider, CHAT, model if provider == "local-deepseek" else "deepseek-flash"
    )
    selection = ModelSelection(
        provider=provider, model=model, reasoning_effort=effort
    )
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    tools = ToolRegistry()
    tool = CountingTool()
    tools.register(tool)
    events = InMemoryEventHandler()
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        sdk = AsyncOpenAI(
            api_key="offline", base_url="https://mock.invalid", http_client=http
        )
        registry.register(
            provider,
            lambda c: OpenAICompatibleAdapter(c, client=sdk),
            config=config,
            replace=True,
        )
        runtime = AgentRuntime(registry, tools)
        with select_model(selection):
            result = await runtime.run("count", event_handler=events)
            assert result.ok and tool.executions == 1
            assert (await runtime.run("next", history=result.messages)).ok
    first, continuation, following = sent
    assert first.get("reasoning_effort") == effort and first["model"] == model
    assert continuation["messages"][-2]["reasoning_content"] == "private"
    assert "private" not in str(following)
    assert "private" not in result.model_dump_json()
    assert "private" not in str(events.events)


def test_anthropic_tool_replay_requires_identical_message_run_and_model():
    config = provider_config("anthropic", MESSAGES, "claude-opus-4-6")
    adapter = AnthropicAdapter(config, client=object())
    tool = ToolCall(id="1", name="count", arguments={"value": 3})
    original = model_response(tool_calls=(tool,), reasoning="private")
    signed = {"type": "thinking", "thinking": "private", "signature": "signed"}
    original.provider = "anthropic"
    original.raw = {"content": [signed, {"type": "text", "text": "discarded"}]}
    clean = original.message.model_copy(update={"reasoning": None})
    request = ModelRequest(
        messages=(clean,),
        model=config.model,
        tools=(CountingTool.definition,),
        extra_body={"thinking": {"type": "adaptive"}},
    )
    estimator = TokenEstimator()

    def tokens():
        return estimator.estimate_messages(
            request.messages, model=config.model, provider="anthropic"
        )

    before = tokens()
    with tool_replays():
        remember(clean, request, original)
        wire = adapter._request_kwargs(request)
        assert wire["messages"][0]["content"][0] == signed
        assert "discarded" not in str(wire) and tokens() > before
        for edit in ({"model": "different"}, {"messages": (clean.model_copy(),)}):
            assert "private" not in str(
                adapter._request_kwargs(request.model_copy(update=edit))
            )
        with tool_replays():
            assert "private" not in str(adapter._request_kwargs(request))
    assert "private" not in str(adapter._request_kwargs(request)) and tokens() == before
