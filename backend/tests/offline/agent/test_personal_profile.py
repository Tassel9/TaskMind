"""Profile-assisted drafts may pass references through the model, never values."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent.profile_context import current_profile, profile_request, requested_fields
from app.agent.runtime import AgentRuntime
from app.models.types import ToolCall
from app.server.rpc.dispatcher import RpcContext
from app.server.rpc.methods import build_dispatcher
from app.tools.registry import ToolRegistry
from tests.offline.agent.test_agent_runtime import (
    CountingTool,
    fake_registry,
    model_response,
)


@pytest.mark.parametrize(
    ("question", "fields"),
    [
        ("请用我的姓名、手机号和电子邮箱写一条报名短信。", ("姓名", "手机", "邮箱")),
        (
            "帮我整理收件信息，填入本人的名字、收货地址、电话和邮政编码。",
            ("姓名", "手机", "地址", "邮编"),
        ),
        ("帮我写个自我介绍，带上我的昵称和院校，不要电话和邮箱。", ("称呼", "学校")),
        ("请帮我查一下我的邮箱。", ("邮箱",)),
        ("我的手机号是多少？", ("手机",)),
        ("我叫什么名字？", ("姓名",)),
        ("帮我整理我的收件信息。", ("姓名", "手机", "地址")),
        ("报名草稿带上我的联系方式，不要邮箱。", ("手机",)),
        ("帮朋友填写个人资料和邮箱。", ()),
        ("请用我的姓名和邮箱起草，不要写邮箱。", ("姓名",)),
        ("我的手机坏了，查一下怎么维修。", ()),
        ("告诉我公司的地址。", ()),
        ("我的邮箱密码是什么？", ()),
        ("帮我写一份表格，填上我的朋友的电话。", ()),
        ("翻译这句话“请写一下我的姓名”。", ()),
        ("帮我写一条报名短信。", ()),
        ("请提醒我填写我的姓名。", ()),
        ("生成示例数据，姓名和手机号自拟。", ()),
    ],
)
def test_field_selection(question, fields):
    assert requested_fields(question) == fields


async def test_desktop_dispatch_uses_names_only_and_never_reads_values():
    store = AsyncMock()
    store.list_fields.return_value = (3, ("姓名", "手机", "地址"))
    prompt = "帮我用我的姓名、手机和邮箱写一条活动报名短信。"
    conv = AsyncMock()
    conv.get.return_value = SimpleNamespace(title="收件资料")
    registry, adapter = fake_registry(
        [
            model_response(content="报名人{{姓名}}，手机{{手机}}。"),
        ]
    )
    runtime = AgentRuntime(registry, ToolRegistry(), provider="fake")

    async def dispatch(**kwargs):
        result = await asyncio.create_task(
            runtime.run(
                kwargs["content"],
                conversation_id=kwargs["conversation_id"],
            )
        )
        return SimpleNamespace(result=result, run=None)

    app = SimpleNamespace(
        profile_store=store,
        conversation_store=conv,
        conversation_service=SimpleNamespace(dispatch=dispatch),
    )
    context = RpcContext(app, SimpleNamespace(desktop_session="main", is_closed=False))
    data = await build_dispatcher().dispatch(
        "conversation.send", {"conversation_id": "c", "content": prompt}, context
    )
    user, answer = data["result"].messages
    assert user.name == "taskmind_profile_0_2_missing_3" and user.content == prompt
    assert answer.content == "报名人{{姓名}}，手机{{手机}}。"
    req = adapter.requests[0]
    assert not req.tools
    (instruction,) = [
        m.content for m in req.messages if m.name == "taskmind_profile_draft"
    ]
    assert "{{姓名}}" in instruction and "{{手机}}" in instruction
    assert "{{邮箱}}" not in instruction and "地址" not in instruction
    store.read.assert_not_awaited()
    store.update.assert_not_awaited()
    assert current_profile("c") is None


@pytest.mark.parametrize("token,mode", [(None, "normal"), ("main", "plan")])
async def test_unverified_and_plan_requests_do_not_touch_profile(token, mode):
    app = SimpleNamespace(
        profile_store=AsyncMock(),
        conversation_store=AsyncMock(),
        conversation_service=AsyncMock(),
    )
    ctx = RpcContext(app, SimpleNamespace(desktop_session=token, is_closed=False))
    await build_dispatcher().dispatch(
        "conversation.send",
        {"conversation_id": "c", "content": "我的邮箱是什么？", "mode": mode},
        ctx,
    )
    app.profile_store.list_fields.assert_not_awaited()
    app.profile_store.read.assert_not_awaited()


async def test_profile_drafts_cannot_execute_tools_and_reset_after_run():
    tools = ToolRegistry()
    counter = CountingTool()
    tools.register(counter)
    registry, adapter = fake_registry(
        [
            model_response(
                tool_calls=(ToolCall(id="x", name="count", arguments={"value": 1}),)
            ),
            model_response(content="请在记忆页补充邮箱。"),
            model_response(content="正常"),
        ]
    )
    runtime = AgentRuntime(registry, tools, provider="fake")
    with profile_request((), "c"):
        result = await runtime.run("我的邮箱是什么？", conversation_id="c")
        assert current_profile("other") is None
    assert result.messages[0].name == "taskmind_profile_none"
    assert counter.executions == 0
    assert not result.tool_calls[0].result.success
    assert not any(req.tools for req in adapter.requests)
    await runtime.run("你好", conversation_id="c")
    assert any(t.name == "count" for t in adapter.requests[-1].tools)
    assert all(
        m.name != "taskmind_profile_draft" for m in adapter.requests[-1].messages
    )
