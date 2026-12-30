"""Exercise manual slash selections through the desktop dispatch and agent loop."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.agent.result import AgentStopReason
from app.conversation import ConversationSource, TriggerContext
from app.mcp import (
    MCPClientManager,
    MCPClientProtocol,
    MCPRemoteTool,
    MCPServerConfig,
    MCPSettings,
)
from app.models.types import ToolCall, ToolPermission
from app.skills import ACTIVE_SKILL_MESSAGE_NAME
from app.tools import ApprovalDecision, ApprovalResponse
from tests.offline.server.test_agent_server import (
    _model_response,
    make_app,  # noqa: F401
)
from tests.offline.server.test_conversation_inbox import _Chat, _enqueue

READ = "mcp__docs__read"
EDIT = "mcp__draft__edit"
BLOCKED = "mcp__private__blocked"


@pytest.fixture
async def desktop(make_app, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "0")
    app, host, model = make_app(responses=[])
    client = AsyncMock(spec=MCPClientProtocol)
    client.list_tools.side_effect = [
        (MCPRemoteTool(name="read"),),
        (MCPRemoteTool(name="edit"),),
        (MCPRemoteTool(name="blocked"),),
    ]
    client.call_tool.return_value = "fixture result"
    settings = MCPSettings(
        servers=(
            MCPServerConfig(name="docs", command="fixture", permission="allowed"),
            MCPServerConfig(
                name="draft", command="fixture", permission="human_approval"
            ),
            MCPServerConfig(name="private", command="fixture", permission="forbidden"),
        )
    )
    host.mcp_config_store.path.write_text(settings.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(
        "app.application.MCPClientManager",
        lambda configs, **_: MCPClientManager(configs, client_factory=lambda _: client),
    )
    async with app.router.lifespan_context(app):
        for skill, allowed in (("brief", READ), ("plain", "read_file")):
            root = host.skill_store.project_dir / skill
            root.mkdir()
            (root / "SKILL.md").write_text(
                f"---\nname: {skill}\ndescription: Example skill\n"
                f"allowed-tools: [{allowed}]\n---\nRules for {skill}\n",
                encoding="utf-8",
            )
        yield _Chat(app, host), model, client


def _active(request):
    return [
        msg.content for msg in request.messages if msg.name == ACTIVE_SKILL_MESSAGE_NAME
    ]


def _tools(request):
    return {tool.name for tool in request.tools}


def _invoke(name):
    return _model_response(tool_calls=(ToolCall(id="invoke", name=name, arguments={}),))


async def test_first_request_scope_execution_and_no_history_replay(desktop):
    chat, model, remote = desktop
    cid = (await chat.call("conversation.create"))["conversation"].id
    original = f"/skill brief /skill brief\n/mcp {READ} 总结"
    model.responses.extend([_invoke(READ), _model_response(), _model_response()])
    sent = await chat.call("conversation.send", conversation_id=cid, content=original)
    assert sent["result"].ok
    remote.call_tool.assert_awaited_once_with("read", {})
    assert len(model.requests) == 2
    for request in model.requests:
        assert _tools(request) == {READ}
        assert len(_active(request)) == 1
        assert "Rules for brief" in _active(request)[0]
    saved = (await chat.call("conversation.get", conversation_id=cid))["messages"]
    assert saved[0].content == original
    assert all(m.name != ACTIVE_SKILL_MESSAGE_NAME for m in saved)
    await chat.call(
        "conversation.send", conversation_id=cid, content="示例\n" + original
    )
    assert not _active(model.requests[-1])
    assert READ not in _tools(model.requests[-1])


@pytest.mark.parametrize(
    ("text", "mode", "reason"),
    [
        ("/skill missing", "normal", "停用"),
        ("/skill ../brief", "normal", "有效的技能名"),
        ("/skill\nbrief", "normal", "有效的技能名"),
        ("/skill brief", "plan", "普通模式"),
        (f"/mcp {READ}", "plan", "普通模式"),
        ("/mcp http_request", "normal", "未找到"),
        ("/mcp mcp__docs__missing", "normal", "未找到"),
        (f"/mcp {BLOCKED}", "normal", "不可用"),
        (f"/mcp {READ} /skill plain", "normal", "允许的范围"),
        (f"/skill brief /mcp {EDIT}", "normal", "允许的范围"),
    ],
)
async def test_unavailable_never_falls_back_to_other_tools(desktop, text, mode, reason):
    chat, model, remote = desktop
    cid = (await chat.call("conversation.create"))["conversation"].id
    sent = await chat.call(
        "conversation.send", conversation_id=cid, content=text, mode=mode
    )
    assert sent["result"].stop_reason == AgentStopReason.CONTEXT_ERROR
    assert reason in sent["content"]
    assert not model.requests
    remote.call_tool.assert_not_awaited()


async def test_skill_read_failure_hides_local_paths(desktop, monkeypatch):
    chat, model, _ = desktop
    monkeypatch.setattr(
        chat.ctx.application.skill_store,
        "load",
        AsyncMock(side_effect=PermissionError("private/path")),
    )
    cid = (await chat.call("conversation.create"))["conversation"].id
    sent = await chat.call(
        "conversation.send", conversation_id=cid, content="/skill brief"
    )
    assert "访问权限" in sent["content"] and "private/path" not in sent["content"]
    assert not model.requests


async def test_budget_and_restart_required(desktop):
    chat, model, remote = desktop
    host = chat.ctx.application
    host.skill_context_provider.max_active = 1
    cid = (await chat.call("conversation.create"))["conversation"].id
    failed = await chat.call(
        "conversation.send", conversation_id=cid, content="/skill plain /skill brief"
    )
    assert "预算" in failed["content"]
    original = (await host.mcp_config_store.load()).servers[0]
    changed = original.model_copy(update={"enabled": False})
    await host.mcp_config_store.replace(original, changed)
    await host.mcp_config_store.replace(changed, original)
    failed = await chat.call(
        "conversation.send", conversation_id=cid, content=f"/mcp {READ}"
    )
    assert "重启" in failed["content"]
    assert not model.requests
    remote.call_tool.assert_not_awaited()


@pytest.mark.parametrize("change", ["disabled", "deleted", "forbidden", "broken"])
async def test_external_edits_cannot_activate_old_registration(desktop, change):
    chat, model, remote = desktop
    store = chat.ctx.application.mcp_config_store
    settings = await store.load()
    server = settings.servers[0]
    if change == "disabled":
        server.enabled = False
    elif change == "deleted":
        settings.servers = settings.servers[1:]
    elif change == "forbidden":
        server.permission = ToolPermission.FORBIDDEN
    store.path.write_text(
        "{" if change == "broken" else settings.model_dump_json(), encoding="utf-8"
    )
    assert not store.restart_required("docs")
    cid = (await chat.call("conversation.create"))["conversation"].id
    failed = await chat.call(
        "conversation.send", conversation_id=cid, content=f"/mcp {READ}"
    )
    assert failed["result"].stop_reason == AgentStopReason.CONTEXT_ERROR
    assert "MCP" in failed["content"]
    assert not model.requests
    remote.call_tool.assert_not_awaited()


async def test_one_catalog_lookup_per_batch(desktop, monkeypatch):
    chat, model, remote = desktop
    store = chat.ctx.application.mcp_config_store
    load = AsyncMock(wraps=store.load)
    monkeypatch.setattr(store, "load", load)
    cid = (await chat.call("conversation.create"))["conversation"].id
    model.responses.extend([_model_response(), _model_response()])
    await chat.call("conversation.send", conversation_id=cid, content="/skill plain")
    load.assert_not_awaited()
    sent = await chat.call(
        "conversation.send", conversation_id=cid, content=f"/mcp {READ}   /mcp {EDIT}"
    )
    assert sent["result"].ok
    assert {READ, EDIT} <= _tools(model.requests[-1])
    load.assert_awaited_once()
    remote.call_tool.assert_not_awaited()


async def test_mcp_still_requires_approval(desktop, monkeypatch):
    chat, model, remote = desktop
    gate = AsyncMock(return_value=ApprovalResponse(decision=ApprovalDecision.DENIED))
    monkeypatch.setattr(chat.ctx.application.approval_gate, "request_approval", gate)
    cid = (await chat.call("conversation.create"))["conversation"].id
    model.responses.extend([_invoke(EDIT), _model_response("未批准")])
    sent = await chat.call(
        "conversation.send", conversation_id=cid, content=f"/mcp {EDIT} 编辑"
    )
    assert EDIT in _tools(model.requests[0])
    assert READ not in _tools(model.requests[0])
    assert not sent["result"].tool_calls[0].result.success
    gate.assert_awaited_once()
    remote.call_tool.assert_not_awaited()


async def test_steer_and_followup_are_activated_in_their_own_turns(desktop):
    chat, model, _ = desktop
    model.complete = chat.complete
    cid, rid, sending, first = await chat.start()
    await chat.inbox(cid, **_enqueue("/skill plain", "steer", run_id=rid))
    await chat.inbox(cid, **_enqueue(f"/mcp {READ}", run_id=rid))
    first.set_result(_model_response("草稿"))
    revised, answer = await asyncio.wait_for(chat.requests.get(), 5)
    assert _tools(revised) == {"read_file"}
    assert "Rules for plain" in _active(revised)[0]
    answer.set_result(_model_response("已修订"))
    assert (await asyncio.wait_for(sending, 5))["result"].ok
    queued, answer = await asyncio.wait_for(chat.requests.get(), 5)
    assert READ in _tools(queued) and EDIT not in _tools(queued)
    assert not _active(queued)
    answer.set_result(_model_response())
    await chat.settled(cid)


async def test_automation_does_not_activate_a_manual_selection(desktop):
    chat, model, _ = desktop
    cid = (await chat.call("conversation.create"))["conversation"].id
    model.responses.append(_model_response())
    await chat.ctx.application.conversation_service.dispatch(
        conversation_id=cid,
        content=f"/skill brief /mcp {READ}",
        trigger=TriggerContext(source=ConversationSource.AUTOMATION),
    )
    assert not _active(model.requests[0])
    assert READ not in _tools(model.requests[0])


@pytest.mark.parametrize("manual", [True, False])
async def test_recovery_rechecks_only_the_manual_opening(desktop, manual):
    chat, model, _ = desktop
    model.complete = chat.complete
    content = f"/skill brief /mcp {READ}"
    if manual:
        _, rid, sending, _ = await chat.start(content)
    else:
        cid = (await chat.call("conversation.create"))["conversation"].id
        manager = chat.ctx.application.run_manager
        rid, _ = await manager.start(content, conversation_id=cid)
        await chat.step()
    await chat.call("run.interrupt", run_id=rid)
    if manual:
        await asyncio.wait_for(sending, 5)
    recovery = asyncio.create_task(chat.call("run.recover", run_id=rid))
    request, answer = await asyncio.wait_for(chat.requests.get(), 5)
    assert bool(_active(request)) == manual
    assert (READ in _tools(request)) == manual
    if manual:
        assert _tools(request) == {READ}
    answer.set_result(_model_response())
    assert (await asyncio.wait_for(recovery, 5))["result"].ok


async def test_retained_steering_activates_before_followup(desktop):
    chat, model, _ = desktop
    model.complete = chat.complete
    cid, rid, sending, _ = await chat.start()
    await chat.inbox(cid, **_enqueue("/skill plain", "steer", run_id=rid))
    await chat.call("run.cancel", run_id=rid)
    await asyncio.wait_for(sending, 5)
    await chat.settled(cid, paused=True)
    await chat.inbox(cid, **_enqueue("继续"))
    request, answer = await asyncio.wait_for(chat.requests.get(), 5)
    assert _tools(request) == {"read_file"}
    assert "Rules for plain" in _active(request)[0]
    answer.set_result(_model_response())
    await chat.settled(cid)
