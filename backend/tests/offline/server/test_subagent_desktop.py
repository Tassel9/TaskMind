"""Real chat dispatch and persistent child supervision, controlled local models."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.agent.collaboration import intent
from app.delegation.store import Store
from app.models.types import AgentMode, Message, MessageRole, ToolCall
from app.server.rpc.dispatcher import RpcContext
from app.server.rpc.methods import build_dispatcher
from app.server.rpc.protocol import JsonRpcError
from tests.offline.agent.test_delegation_tools import _app
from tests.offline.run.test_run_manager import fake_registry, model_response
from tests.offline.server.test_agent_server import (
    _model_response,
    _require_result,
    _rpc_call,
    _rpc_request,
    make_app,  # noqa: F401
)

_HEADERS = {"origin": "null", "X-TaskMind-Desktop": "b" * 64}
_WRITE = "请分工写一份周报。周一报名 21 人，周二报名 12 人。"
_COMPARE = "请让两个 Agent 并行核对以下数字，原稿 21 人，草稿 12 人。"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    monkeypatch.delenv("TASKMIND_SUBAGENTS", raising=False)


def _call(ws, method, **args):
    return _require_result(_rpc_call(ws, 1, method, args)[0])


def _client(app):
    dispatcher = build_dispatcher()
    socket = SimpleNamespace(desktop_session="local", is_closed=False)
    ctx = RpcContext(app, socket)

    async def call(method, **args):
        name = method if "." in method else "subagent." + method
        return await dispatcher.dispatch(name, args, ctx)

    return call, socket


def test_websocket_original_chat_and_parent_history(make_app):  # noqa: F811
    app, host, adapter = make_app(responses=[])
    app.state.desktop_token = _HEADERS["X-TaskMind-Desktop"]
    with TestClient(app, client=("127.0.0.1", 10032)) as client:
        with client.websocket_connect("/rpc") as ws:
            for kind in ("list", "configure", "cancel"):
                reply, _ = _rpc_call(ws, 1, "subagent." + kind, {"enabled": True})
                assert reply["error"]["code"] == -32001
            other = _call(ws, "conversation.create")["conversation"]["id"]
            adapter.responses.append(_model_response("ordinary"))
            _call(ws, "conversation.send", conversation_id=other, content=_WRITE)
            assert len(adapter.requests) == 1
        with client.websocket_connect("/rpc", headers=_HEADERS) as ws:
            assert _call(ws, "subagent.list") == {
                "enabled": True,
                "full": False,
                "source": "default",
                "jobs": [],
            }
            assert "spawn_agent" not in host.tool_registry.names()
            owner = _call(ws, "conversation.create")["conversation"]["id"]
            adapter.responses.extend(
                _model_response(s) for s in ("稿甲", "建议乙", "合稿")
            )
            result = _call(
                ws,
                "conversation.send",
                conversation_id=owner,
                content=_WRITE,
                input_id=str(uuid4()),
            )
            assert result["content"] == "合稿", result
            parent = result["run"]["id"]
            jobs = _call(
                ws, "subagent.list", conversation_id=owner, parent_run_id=parent
            )["jobs"]
            assert len(jobs) == 2
            assert {j["role"] for j in jobs} == {"draft", "review"}
            assert {j["parent_run_id"] for j in jobs} == {parent}
            assert all(j["task"] == _WRITE and not j["background"] for j in jobs)
            assert len(adapter.requests) == 4
            assert "稿甲" in str(adapter.requests[-1].messages)
            assert "建议乙" in str(adapter.requests[-1].messages)
            assert not any(r.tools for r in adapter.requests[1:])
            assert result["result"]["usage"]["total_tokens"] == 45
            detail = _call(ws, "conversation.get", conversation_id=owner)
            assert [m["content"] for m in detail["messages"]] == [_WRITE, "合稿"]
            assert not _call(
                ws, "subagent.list", conversation_id=other, parent_run_id=parent
            )["jobs"]
            assert _call(ws, "run.list", conversation_id=owner)["count"] == 1
            assert not build_dispatcher().has_method("subagent.compose")


def test_websocket_three_levels_and_persistence(make_app, monkeypatch):  # noqa: F811
    def build():
        app, host, adapter = make_app(responses=[])
        app.state.desktop_token = _HEADERS["X-TaskMind-Desktop"]
        return app, host, adapter

    monkeypatch.setenv("TASKMIND_SUBAGENTS", "0")
    app, host, adapter = build()
    with TestClient(app, client=("127.0.0.1", 10032)) as client:
        with client.websocket_connect("/rpc", headers=_HEADERS) as ws:
            assert not _call(ws, "subagent.list")["enabled"]
            assert _call(ws, "subagent.list")["source"] == "environment"
            assert _call(ws, "subagent.configure", enabled=True, full=True)["full"]
            assert "spawn_agent" in host.tool_registry.names()
            assert not host.tool_registry.is_allowed_for_mode(
                "spawn_agent", AgentMode.PLAN
            )
            assert not _call(ws, "subagent.configure", enabled=True)["full"]
            assert "spawn_agent" not in host.tool_registry.names()
            assert not adapter.requests
    app, host, adapter = build()
    with TestClient(app, client=("127.0.0.1", 10032)) as client:
        with client.websocket_connect("/rpc", headers=_HEADERS) as ws:
            assert _call(ws, "subagent.list") == {
                "enabled": True,
                "full": False,
                "source": "desktop",
                "jobs": [],
            }
            assert not _call(ws, "subagent.configure", enabled=False)["enabled"]
            assert not adapter.requests
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    app, host, adapter = build()
    with TestClient(app, client=("127.0.0.1", 10032)) as client:
        with client.websocket_connect("/rpc", headers=_HEADERS) as ws:
            assert not _call(ws, "subagent.list")["enabled"]
            assert host.subagent_supervisor is None
            owner = _call(ws, "conversation.create")["conversation"]["id"]
            adapter.responses.append(_model_response("周报正文"))
            _call(
                ws, "conversation.send", conversation_id=owner,
                content="帮我写周报并校对，只给合稿。",
            )
            assert len(adapter.requests) == 1
            assert "最终文稿正文" in adapter.requests[0].messages[-1].content
            assert not _call(ws, "subagent.list", conversation_id=owner)["jobs"]


def test_websocket_parent_cancellation(make_app):  # noqa: F811
    app, host, adapter = make_app(blocking=True)
    app.state.desktop_token = _HEADERS["X-TaskMind-Desktop"]
    with TestClient(app, client=("127.0.0.1", 10032)) as client:
        with client.websocket_connect("/rpc", headers=_HEADERS) as ws:
            owner = _call(ws, "conversation.create")["conversation"]["id"]
            ws.send_text(
                _rpc_request(
                    2,
                    "conversation.send",
                    {"conversation_id": owner, "content": _COMPARE},
                )
            )
            end = time.monotonic() + 6
            while len(adapter.requests) < 2:
                assert time.monotonic() < end
                time.sleep(0.02)
            jobs = _call(ws, "subagent.list", conversation_id=owner)["jobs"]
            assert len(jobs) == 2 and all(j["status"] == "running" for j in jobs)
            run_id = jobs[0]["parent_run_id"]
            result = _call(ws, "run.cancel", run_id=run_id)
            assert result["run"]["status"] == "cancelled"
            rows = _call(ws, "subagent.list", conversation_id=owner)["jobs"]
            assert all(j["status"] == "cancelled" for j in rows)
            assert len(adapter.requests) == 2 and adapter.cancelled


@pytest.mark.parametrize("mode,text", [("write", _WRITE), ("compare", _COMPARE)])
async def test_parallel_explicit_material_parent_budget(tmp_path, mode, text):
    registry, adapter = fake_registry([])
    app = _app(tmp_path, registry)
    app.desktop_approval = True
    both = asyncio.Event()
    release = asyncio.Event()
    requests = []

    async def complete(req):
        prompt = str(req.messages)
        requests.append(prompt)
        if len(requests) <= 2:
            number = len(requests)
            if number == 2:
                both.set()
            await release.wait()
            return _model_response(f"part-{number}")
        return _model_response("final result")

    adapter.complete = complete
    await app.start()
    call, _ = _client(app)
    try:
        owner = (
            await app.conversation_store.create(
                messages=[Message(role=MessageRole.USER, content="HIDDEN-CONTENT")]
            )
        ).id
        run = asyncio.create_task(
            call("conversation.send", conversation_id=owner, content=text)
        )
        await asyncio.wait_for(both.wait(), 5)
        jobs = (await call("list", conversation_id=owner))["jobs"]
        assert len(jobs) == 2
        assert {j["role"] for j in jobs if j["status"] == "running"} == {
            "draft",
            "review",
        }
        assert all(j["mode"] == mode for j in jobs)
        assert all("part-" not in p and "HIDDEN-CONTENT" not in p for p in requests)
        release.set()
        result = await run
        assert result["content"] == "final result"
        assert len(requests) == 3 and all(text in p for p in requests)
        assert "part-1" in requests[2] and "part-2" in requests[2]
        assert ("交叉核对" if mode == "compare" else "最终文稿") in requests[2]
        assert (await app.conversation_store.get(owner)).message_count == 3
        ledger = app.checkpoint_store.model_requests
        totals = await ledger.snapshot_for_trace(result["run"].id)
        assert totals.calls == 3 and totals.tokens == 45
    finally:
        release.set()
        await app.close()


@pytest.mark.parametrize("action", ["cancel", "disable"])
async def test_child_stop_with_parent_fallback(tmp_path, action):
    registry, adapter = fake_registry([])
    app = _app(tmp_path, registry)
    app.desktop_approval = True
    started, stopped = [], []
    both = asyncio.Event()
    release = asyncio.Event()

    async def complete(req):
        started.append(req)
        if len(started) == 3:
            return model_response(content="parent answer")
        if len(started) == 2:
            both.set()
        try:
            await release.wait()
            return model_response(content="ok")
        finally:
            stopped.append(req)

    adapter.complete = complete
    await app.start()
    call, _ = _client(app)
    try:
        owner = (await app.conversation_store.create()).id
        other = (await app.conversation_store.create()).id
        worker = app.subagent_supervisor
        run = asyncio.create_task(
            call("conversation.send", conversation_id=owner, content=_WRITE)
        )
        await asyncio.wait_for(both.wait(), 5)
        jobs = (await call("list", conversation_id=owner))["jobs"]
        job = jobs[0]["job_id"]
        with pytest.raises(JsonRpcError):
            await call("cancel", conversation_id=other, job_id=job)
        assert not (await call("list", conversation_id=other))["jobs"]
        if action == "cancel":
            await call("cancel", conversation_id=owner, job_id=job)
        else:
            await call("configure", enabled=False)
            await call("configure", enabled=True)
            with pytest.raises(PermissionError):
                worker.store.submit(owner, "old", "late", "late", None)
        release.set()
        result = await run
        expected = 1 if action == "cancel" else 2
        assert f"有 {expected} 项分工未完成" in result["content"]
        assert "parent answer" in result["content"]
        assert len(stopped) == 2 and len(started) == 3
        assert (
            len([j for j in worker.store.recent(owner) if j["status"] == "cancelled"])
            == expected
        )
        assert not worker.store.candidates(4)
        await app.conversation_lifecycle.delete(owner)
        assert worker.store.recent(owner) == []
        with pytest.raises(JsonRpcError):
            await call("list", conversation_id=owner)
    finally:
        release.set()
        await app.close()


async def test_hot_full_tools_and_ordinary_single_answer(tmp_path):
    delegation = ToolCall(
        id="d1", name="delegate_agent", arguments={"task": "核对编号 X20"}
    )
    registry, adapter = fake_registry(
        [
            model_response(content="direct"),
            model_response(tool_calls=(delegation,)),
            model_response(content="matched X20"),
            model_response(content="on"),
            model_response(content="off again"),
        ]
    )
    app = _app(tmp_path, registry)
    app.desktop_approval = True
    await app.start()
    call, _ = _client(app)
    try:
        owner = (await app.conversation_store.create()).id
        await call("conversation.send", conversation_id=owner, content="请写一段摘要")
        assert (
            len(adapter.requests) == 1
            and not (await call("list", conversation_id=owner))["jobs"]
        )
        await call("configure", enabled=True, full=True)
        active = await call(
            "conversation.send", conversation_id=owner, content="请委派核对"
        )
        assert active["result"].tool_calls[0].result.success
        jobs = (await call("list", conversation_id=owner))["jobs"]
        assert len(jobs) == 1 and jobs[0]["output"] == "matched X20"
        assert jobs[0]["parent_run_id"] == active["run"].id and "role" not in jobs[0]
        await call("configure", enabled=False)
        await call("conversation.send", conversation_id=owner, content=_WRITE)
        assert [
            "delegate_agent" in {tool.name for tool in req.tools}
            for req in adapter.requests
        ] == [False, True, False, True, False]
    finally:
        await app.close()


@pytest.mark.parametrize("limit", [1, 2])
async def test_tight_budget_reserves_parent(tmp_path, monkeypatch, limit):
    monkeypatch.setenv("RUN_BUDGET_HARD_MODEL_CALLS", str(limit))
    registry, adapter = fake_registry([model_response(content="direct")])
    app = _app(tmp_path, registry)
    app.desktop_approval = True
    await app.start()
    call, _ = _client(app)
    try:
        owner = (await app.conversation_store.create()).id
        result = await call("conversation.send", conversation_id=owner, content=_WRITE)
        assert "预算不足" in result["content"] and "direct" in result["content"]
        assert len(adapter.requests) == 1
        assert not (await call("list", conversation_id=owner))["jobs"]
        with pytest.raises(JsonRpcError):
            await call("list", parent_run_id=result["run"].id)
        with pytest.raises(JsonRpcError):
            await call("configure", enabled=False, full=True)
    finally:
        await app.close()


def test_old_run_filter_and_fenced_disconnected_commands(tmp_path):
    store = Store(tmp_path / "children.db")
    store.initialize()
    with pytest.raises(PermissionError):
        store.configure(1, lambda: False)
    assert store.setting() is None
    for n in range(62):
        item = store.submit("chat", f"run{n}", "r", "task", None)
        store.abandon(item["job_id"], None)
    assert len(store.recent("chat")) == 60
    assert store.recent("chat", "run0")[0]["parent_run_id"] == "run0"
    assert store.recent("other", "run0") == []


async def test_lost_desktop_session_cannot_open_tools(tmp_path, monkeypatch):
    registry, _ = fake_registry([])
    app = _app(tmp_path, registry)
    app.desktop_approval = True
    await app.start()
    call, socket = _client(app)
    try:
        store = app.subagents.store
        save = store.configure
        visible = []

        def disconnect(level, connected):
            visible.append("spawn_agent" in app.tool_registry.names())
            socket.is_closed = True
            return save(level, connected)

        monkeypatch.setattr(store, "configure", disconnect)
        with pytest.raises(JsonRpcError):
            await call("configure", enabled=True, full=True)
        assert visible == [False]
        assert store.setting() is None
        assert "spawn_agent" not in app.tool_registry.names()
    finally:
        await app.close()


@pytest.mark.parametrize(
    "text",
    [
        "请写一封邮件",
        "帮我写简报，不用再复核。",
        "起草一份交接单，别再检查了。",
        "不用对比两份报价，只帮我写段话。",
        "两份文档怎么对比？",
        "帮我写报告，不需要单独审稿。",
        "解释一下多 Agent 协作写作",
        "不要分工写这封邮件",
        "请不要让两个 Agent 复核",
        "请分工读写，保存到文件",
        "多 Agent 协作是什么？",
        "我只需要你自己做，帮我对比这两份报价。",
        "帮我分析‘两个助手分别作答’这句话。",
        "请写一篇多智能体协作入门文章。",
        "请分工检查工作区里的 report.csv 并把结果保存为 result.md",
        "请并行分析一下我的邮件，查询 Gmail 里谁没回复",
        "请分工整理本地文件夹里的照片",
        "从文件读取后对比两份清单。",
        "帮我对比这两份报价后发给小李。",
        "给我一个例子，介绍怎么核对两份清单。",
        "核对下面两份清单，但别分工。",
        "请改写这段话：请分工写一份报告。",
        pytest.param("请" + "让" * 12000 + "并行写作。", id="long-directive"),
    ],
)
def test_direct_requests(text):
    assert intent(text) is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("帮我写一份简报，再独立审核一遍，材料如下。", "write"),
        ("核对下面两份清单，找出冲突或差异。", "compare"),
        ("帮我对比这两份报价。", "compare"),
        ("请分头起草，讨论后给出完整邮件。", "write"),
        ("帮我起草交接说明，写完请另一个助手审一下。", "write"),
        ("写一份中文自荐信并校对，以下是经历。", "write"),
        ("协作写作：请准备周报。", "write"),
        ("请用两个 Agent 分别审阅原文。", "compare"),
    ],
)
def test_joint_requests(text, expected):
    assert intent(text) == expected


async def test_bad_child_response_keeps_charges_and_followup_is_clean(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("RUN_BUDGET_WARNING_MODEL_CALLS", "5")
    monkeypatch.setenv("RUN_BUDGET_FINALIZATION_MODEL_CALLS", "10")
    registry, adapter = fake_registry(
        [
            _model_response("private-review"),
            _model_response(""),
            _model_response("parent-only"),
            _model_response("shorter"),
        ]
    )
    app = _app(tmp_path, registry)
    app.desktop_approval = True
    await app.start()
    call, _ = _client(app)
    try:
        owner = (await app.conversation_store.create()).id
        result = await call("conversation.send", conversation_id=owner, content=_WRITE)
        assert "有 1 项分工未完成" in result["content"]
        assert "parent-only" in result["content"]
        assert result["result"].usage.total_tokens == 45
        totals = await app.checkpoint_store.model_requests.snapshot_for_trace(
            result["run"].id
        )
        assert totals.calls == 3 and totals.tokens == 45
        await call("conversation.get", conversation_id=owner)
        await call("conversation.get", conversation_id=owner)
        assert len(adapter.requests) == 3
        follow = await call(
            "conversation.send", conversation_id=owner, content="再短一点"
        )
        assert follow["content"] == "shorter" and len(adapter.requests) == 4
        prompt = str(adapter.requests[-1].messages)
        assert _WRITE in prompt and "parent-only" in prompt
        assert "taskmind_team" not in prompt and "private-review" not in prompt
    finally:
        await app.close()


@pytest.mark.parametrize("interrupt_at", [2, 3])
async def test_recovery_reuses_responses_without_resubmission(tmp_path, interrupt_at):
    registry, adapter = fake_registry([])
    app = _app(tmp_path, registry)
    app.desktop_approval = True
    requests = []
    blocked = asyncio.Event()

    async def complete(req):
        requests.append(req)
        n = len(requests)
        if n == interrupt_at:
            blocked.set()
            await asyncio.Event().wait()
        return _model_response(f"part-{n}")

    adapter.complete = complete
    await app.start()
    call, _ = _client(app)
    try:
        await call("configure", enabled=True, full=True)
        owner = (await app.conversation_store.create()).id
        send = asyncio.create_task(
            call("conversation.send", conversation_id=owner, content=_COMPARE)
        )
        await asyncio.wait_for(blocked.wait(), 5)
        jobs = (await call("list", conversation_id=owner))["jobs"]
        parent = jobs[0]["parent_run_id"]
        await app.run_manager.interrupt(parent)
        await send
        before = (await call("list", conversation_id=owner))["jobs"]
        assert not any(j["status"] in ("queued", "running") for j in before)
        resumed = await call("run.recover", run_id=parent)
        assert resumed["result"].ok
        assert len(requests) == interrupt_at + 1 and not requests[-1].tools
        assert (await call("list", conversation_id=owner))["jobs"] == before
        if interrupt_at == 3:
            assert "part-1" in str(requests[-1].messages)
            assert "part-2" in str(requests[-1].messages)
        else:
            assert "上次分工未全部完成" in resumed["result"].content
    finally:
        await app.close()
