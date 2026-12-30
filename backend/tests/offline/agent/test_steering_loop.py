"""Check steer admission against the actual model request and final Run."""

import pytest

from app.agent.budget import RunBudgetConfig
from app.agent.collaboration import DRAFT_INSTRUCTION
from app.agent.decision_context import Delivery, bind
from app.agent.events import AgentEvent, AgentEventType, InMemoryEventHandler
from app.agent.neutral_delivery import NeutralPlan
from app.agent.profile_context import profile_request
from app.agent.runtime import AgentRuntime
from app.agent.turn_input import bind_input
from app.models.types import Message, MessageRole, ToolCall
from app.tools.registry import ToolRegistry
from tests.offline.agent.test_agent_runtime import (
    CountingTool,
    fake_registry,
    model_response,
)


def user(text: str) -> Message:
    return Message(role=MessageRole.USER, content=text)


class Inputs(InMemoryEventHandler):
    """Offer a batch exactly as the first model step finishes."""

    conversation_id = "chat"
    run_id = "run"
    initial: tuple[Message, ...] = ()
    steered = False
    closed = False
    pending: tuple[Message, ...] = ()

    async def emit(self, event: AgentEvent) -> None:
        await super().emit(event)
        if event.type == AgentEventType.MODEL_COMPLETED and event.step == 1:
            self.pending = (user("改成表格"), user("加一列总价"))

    async def admit(self) -> None:
        pass

    async def take(self, before=None) -> tuple[Message, ...]:
        assert not self.closed
        batch, self.pending = self.pending, ()
        self.steered |= bool(batch)
        return batch

    async def finish_if_empty(self) -> bool:
        self.closed = not self.pending
        return self.closed


@pytest.mark.parametrize("reuse", [True, False])
async def test_text_then_steering_keeps_first_reply_and_admits_one_batch(reuse):
    registry, adapter = fake_registry([
        model_response(content="列表"),
        model_response(content="表格"),
    ])
    inputs = Inputs()
    runtime = AgentRuntime(
        registry, ToolRegistry(), provider="fake", prefix_reuse_enabled=reuse
    )
    with bind_input(inputs):
        result = await runtime.run(
            "按顺序列出", conversation_id="chat", run_id="run", event_handler=inputs
        )
    assert inputs.closed and result.steps == len(adapter.requests) == 2
    assert result.steered and not result.learnable
    assert adapter.requests[1].messages == result.messages[:-1]
    assert [m.content for m in result.messages] == [
        "按顺序列出", "列表", "改成表格", "加一列总价", "表格",
    ]
    assert result.messages[2:4] == (user("改成表格"), user("加一列总价"))
    starts = [e for e in inputs.events if e.type == AgentEventType.MODEL_STARTED]
    assert starts[1].cache_prefix_reused is reuse


@pytest.mark.parametrize("limit", ["steps", "budget", "other_run"])
async def test_no_steering_claim_without_authority_or_another_step(limit):
    registry, adapter = fake_registry([model_response(content="已答复")])
    runtime = AgentRuntime(
        registry, ToolRegistry(), provider="fake",
        max_steps=1 if limit == "steps" else 3,
        run_budget_config=RunBudgetConfig(
            _env_file=None, hard_model_calls=1 if limit == "budget" else 3,
        ),
    )
    inputs = Inputs()
    with bind_input(inputs):
        result = await runtime.run(
            "原请求", conversation_id="chat", event_handler=inputs,
            run_id="other" if limit == "other_run" else "run",
        )
    assert result.ok and len(adapter.requests) == 1
    assert not result.steered and "steered" not in result.model_dump()
    assert inputs.pending and not inputs.closed


async def test_steer_can_change_draft_format_without_replaying_a_stale_prefix():
    registry, adapter = fake_registry([
        model_response(content="初稿"), model_response(content="更新为表格"),
    ])
    inputs = Inputs()
    with bind_input(inputs):
        result = await AgentRuntime(registry, ToolRegistry(), provider="fake").run(
            "请写一份通知，只给正文", conversation_id="chat", run_id="run",
            event_handler=inputs,
        )
    before, after = adapter.requests
    assert before.messages[-1].content == DRAFT_INSTRUCTION
    assert all(m.content != DRAFT_INSTRUCTION for m in after.messages)
    assert after.messages == result.messages[:-1]


@pytest.mark.parametrize("retained", [True, False])
async def test_steer_overrides_literal_shortcut_while_preserving_tool_limits(retained):
    prompt = "只列出名称"
    task = Delivery(
        "chat", prompt, NeutralPlan("旧格式", no_tools=True, literal="甲\n乙"),
        instruct=True, restrict=True, direct=True, isolated=True,
    )
    inputs = Inputs()
    change = (user("改成一行"),)
    if retained:
        inputs.initial = change
        inputs.steered = True
    else:
        inputs.pending = change
    tools = ToolRegistry()
    counter = CountingTool()
    tools.register(counter)
    registry, adapter = fake_registry([
        model_response(tool_calls=(
            ToolCall(id="x", name="count", arguments={"value": 1}),
        )),
        model_response(content="甲、乙"),
    ])
    with bind(task), bind_input(inputs):
        result = await AgentRuntime(registry, tools, provider="fake").run(
            prompt, conversation_id="chat", run_id="run"
        )
    expected = (*change, user(prompt)) if retained else (user(prompt), *change)
    assert adapter.requests[0].messages == expected
    assert all(not request.tools for request in adapter.requests)
    assert counter.executions == 0 and not result.tool_calls[0].result.success
    assert result.steered and result.content == "甲、乙"


@pytest.mark.parametrize(
    ("change", "marker", "fields"),
    [
        ("改短一点", "0_2", ["姓名", "手机"]),
        ("不要用我的手机号，另加邮箱", "0", ["姓名"]),
        ("只留手机", "2", ["手机"]),
        ("撤销资料授权", "none", []),
    ],
)
async def test_profile_steer_can_only_reduce_the_local_preview_scope(
    change, marker, fields,
):
    inputs = Inputs()
    inputs.pending = (user(change),)
    registry, adapter = fake_registry([model_response(content="草稿")])
    tools = ToolRegistry()
    tools.register(CountingTool())
    with bind_input(inputs), profile_request(("姓名", "手机"), "chat"):
        result = await AgentRuntime(registry, tools, provider="fake").run(
            "请用我的姓名和手机写一条报名短信", conversation_id="chat", run_id="run"
        )
    assert result.messages[-2].name == "taskmind_profile_" + marker
    request, = adapter.requests
    assert not request.tools
    instruction, = (
        m.content for m in request.messages if m.name == "taskmind_profile_draft"
    )
    for key in ("姓名", "手机", "邮箱"):
        assert ("{{" + key + "}}" in instruction) == (key in fields)
