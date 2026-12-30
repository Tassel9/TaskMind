"""Exercise main-agent inbox admission, dispatch and persistence with offline models."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.models.types import MessageRole
from app.server.rpc.dispatcher import RpcContext
from app.server.rpc.protocol import INVALID_STATE, RESOURCE_NOT_FOUND, JsonRpcError
from tests.offline.server.test_agent_server import (
    ApprovalProbeTool,
    _drain_until,
    _model_response,
    _model_with_tool_call,
    _require_result,
    _rpc_call,
    _rpc_request,
    make_app,  # noqa: F401
)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "0")


def _contents(items):
    return [item["content"] for item in items]


def _users(messages):
    return [m.content for m in messages if m.role == MessageRole.USER]


def _enqueue(content, delivery="followup", mode="normal", **params):
    return dict(
        action="enqueue",
        item_id=str(uuid4()),
        mode=mode,
        content=content,
        delivery=delivery,
        **params,
    )


def test_websocket_steer_while_waiting_for_tool_approval(make_app):  # noqa: F811
    app, host, adapter = make_app(
        responses=[_model_with_tool_call(), _model_response("已核对")]
    )
    app.state.desktop_token = "c" * 64
    headers = {"origin": "null", "X-TaskMind-Desktop": app.state.desktop_token}
    probe = ApprovalProbeTool()
    with TestClient(app, client=("127.0.0.1", 10032)) as client:
        client.portal.call(lambda: host.tool_registry.register(probe))
        with client.websocket_connect("/rpc") as unverified:
            cid = _require_result(_rpc_call(unverified, 1, "conversation.create")[0])[
                "conversation"
            ]["id"]
            for action in ({"action": "list"}, _enqueue("未验证的请求")):
                denied, _ = _rpc_call(
                    unverified,
                    2,
                    "conversation.inbox",
                    {"conversation_id": cid, **action},
                )
                assert denied["error"]["code"] == INVALID_STATE
        with client.websocket_connect("/rpc", headers=headers) as ws:
            ws.send_text(
                _rpc_request(
                    2,
                    "conversation.send",
                    {
                        "conversation_id": cid,
                        "content": "执行审批",
                    },
                )
            )
            approval = _drain_until(
                ws, lambda msg: msg.get("method") == "approval.required"
            )["params"]["approval"]
            rid = approval["run_id"]

            def inbox(**params):
                body = dict(conversation_id=cid, run_id=rid, **params)
                return _require_result(_rpc_call(ws, 3, "conversation.inbox", body)[0])

            first = _enqueue("核对数字")
            inbox(**first)
            inbox(**_enqueue("补充来源"))
            inbox(**_enqueue("注明单位"))
            moved = inbox(action="steer", item_id=first["item_id"])
            assert _contents(moved["steering"]) == ["核对数字"]
            assert _contents(moved["queue"]) == ["补充来源", "注明单位"]
            batch = inbox(action="steer_all")
            assert not batch["queue"]
            assert _contents(batch["steering"]) == ["核对数字", "补充来源", "注明单位"]
            assert probe.executions == 0 and len(adapter.requests) == 1

            ws.send_text(
                _rpc_request(
                    4,
                    "approval.approve",
                    {
                        "approval_id": approval["id"],
                    },
                )
            )
            result = _require_result(_drain_until(ws, lambda msg: msg.get("id") == 2))
            assert result["run"]["id"] == rid
            assert result["content"] == "已核对"
            assert probe.executions == 1 and len(adapter.requests) == 2
            messages = adapter.requests[-1].messages
            assert _users(messages) == ["执行审批", "核对数字", "补充来源", "注明单位"]
            tool = next(i for i, m in enumerate(messages) if m.role == "tool")
            assert messages[tool].tool_call_id == "ap-1"
            assert _users(messages[tool + 1 :]) == ["核对数字", "补充来源", "注明单位"]


class _Chat:
    """A desktop RPC client and a rendezvous at each model request."""

    def __init__(self, app, host):
        self.dispatcher = app.state.dispatcher
        socket = SimpleNamespace(
            desktop_session="local", is_closed=False, hub=app.state.hub
        )
        self.ctx = RpcContext(host, socket)
        self.requests = asyncio.Queue()

    async def complete(self, request):
        reply = asyncio.get_running_loop().create_future()
        self.requests.put_nowait((request, reply))
        return await reply

    async def step(self):
        request, reply = await asyncio.wait_for(self.requests.get(), 5)
        return _users(request.messages), reply

    async def call(self, method, **params):
        return await self.dispatcher.dispatch(method, params, self.ctx)

    async def inbox(self, cid, action="list", **params):
        return await asyncio.wait_for(
            self.call(
                "conversation.inbox", conversation_id=cid, action=action, **params
            ),
            5,
        )

    async def start(self, text="初稿", mode="normal"):
        cid = (await self.call("conversation.create"))["conversation"].id
        task = asyncio.create_task(
            self.call(
                "conversation.send",
                conversation_id=cid,
                content=text,
                mode=mode,
                input_id=str(uuid4()),
            )
        )
        users, first = await self.step()
        assert users == [text]
        rid = (await self.inbox(cid))["run_id"]
        assert rid
        return cid, rid, task, first

    async def settled(self, cid, *, paused=False):
        async with asyncio.timeout(5):
            while True:
                state = await self.inbox(cid)
                idle = not state["run_id"] and not state["active"]
                pending = state["queue"] or state["steering"]
                if idle and state["paused"] == paused and (paused or not pending):
                    return state
                await asyncio.sleep(0.01)


@asynccontextmanager
async def _host(make):
    app, host, adapter = make(responses=[])
    chat = _Chat(app, host)
    adapter.complete = chat.complete
    async with app.router.lifespan_context(app):
        yield chat


@pytest.fixture
async def chat(make_app):  # noqa: F811
    async with _host(make_app) as client:
        yield client


async def test_steer_after_text_reply_and_fifo_followups(chat):
    cid, rid, sending, first = await chat.start()
    steer = _enqueue("改为三句", "steer", run_id=rid)
    a = _enqueue("待修改", run_id=rid)
    b = _enqueue("直接删除", run_id=rid)
    c = _enqueue("总结", run_id=rid)
    queued = await chat.inbox(cid, **a)
    await chat.inbox(cid, **b)
    await chat.inbox(cid, **c)
    await chat.inbox(cid, "edit", item_id=a["item_id"], content="先翻译")
    await chat.inbox(cid, "remove", item_id=b["item_id"])
    await chat.inbox(cid, **b)  # A lost receipt must not undo a later removal.
    pending, duplicate = await asyncio.gather(
        chat.inbox(cid, **steer), chat.inbox(cid, **steer)
    )
    for state in (pending, duplicate):
        assert state["revision"] > queued["revision"]
        assert _contents(state["queue"]) == ["先翻译", "总结"]
        assert _contents(state["steering"]) == ["改为三句"]
    assert not sending.done()

    first.set_result(_model_response("原始回答"))
    users, revised = await chat.step()
    assert users == ["初稿", "改为三句"]
    claimed = await chat.inbox(cid, **steer)
    assert claimed["run_id"] == rid and not claimed["steering"]
    assert not claimed["automatic"]
    assert claimed["active"][0]["before"] == "原始回答"
    assert _contents(claimed["active"]) == ["改为三句"]
    revised.set_result(_model_response("新回答"))
    result = await asyncio.wait_for(sending, 5)
    assert result["run"].id == rid and result["content"] == "新回答"
    assert result["result"].steered and not result["result"].learnable

    users, translation = await chat.step()
    assert users == ["初稿", "改为三句", "先翻译"]
    active = await chat.inbox(cid)
    assert active["run_id"] != rid
    assert active["automatic"] and active["mode"] == "normal"
    assert _contents(active["active"]) == ["先翻译"]
    assert _contents(active["queue"]) == ["总结"]
    translation.set_result(_model_response("译文"))
    users, summary = await chat.step()
    assert users == ["初稿", "改为三句", "先翻译", "总结"]
    summary.set_result(_model_response("摘要"))
    await chat.settled(cid)
    replay = await chat.inbox(cid, **c)
    assert not replay["queue"] and not replay["active"] and not replay["run_id"]
    assert (await chat.call("run.list", conversation_id=cid))["count"] == 3
    saved = await chat.call("conversation.get", conversation_id=cid)
    assert saved["conversation"].title == "初稿"
    assert [m.content for m in saved["messages"]] == [
        "初稿",
        "原始回答",
        "改为三句",
        "新回答",
        "先翻译",
        "译文",
        "总结",
        "摘要",
    ]


@pytest.mark.parametrize("stop", ["cancel", "interrupt"])
async def test_stop_keeps_pending_steer_until_next_send(make_app, stop):  # noqa: F811
    async with _host(make_app) as chat:
        cid, rid, sending, _ = await chat.start()
        edit = _enqueue("原条件", "steer", run_id=rid)
        removed = _enqueue("先去掉", "steer", run_id=rid)
        await chat.inbox(cid, **edit)
        await chat.inbox(cid, **removed)
        await chat.inbox(cid, "edit", item_id=edit["item_id"], content="补充条件")
        await chat.inbox(cid, "remove", item_id=removed["item_id"])
        await chat.call(f"run.{stop}", run_id=rid)
        await asyncio.wait_for(sending, 5)
        waiting = await chat.settled(cid, paused=True)
        assert _contents(waiting["steering"]) == ["补充条件"]
        assert chat.requests.empty()

    async with _host(make_app) as reopened:
        assert (await reopened.inbox(cid))["paused"]
        await reopened.inbox(cid, **_enqueue("继续"))
        users, reply = await reopened.step()
        assert users == ["初稿", "补充条件", "继续"]
        reply.set_result(_model_response("已继续"))
        await reopened.settled(cid)
        saved = (await reopened.call("conversation.get", conversation_id=cid))[
            "messages"
        ]
        assert _users(saved) == users
        replay = await reopened.inbox(cid, **edit)
        assert not (replay["queue"] or replay["steering"] or replay["run_id"])


async def test_cancel_after_steer_admission_is_not_a_second_delivery(chat):
    cid, rid, sending, first = await chat.start()
    steer = _enqueue("修改措辞", "steer", run_id=rid)
    await chat.inbox(cid, **steer)
    first.set_result(_model_response("原结果"))
    users, _ = await chat.step()
    assert users == ["初稿", "修改措辞"]
    await chat.call("run.cancel", run_id=rid)
    await asyncio.wait_for(sending, 5)
    replay = await chat.inbox(cid, **steer)
    assert not (replay["steering"] or replay["queue"] or replay["active"])
    saved = (await chat.call("conversation.get", conversation_id=cid))["messages"]
    assert _users(saved) == users


async def test_send_immediately_after_stop_before_history_commit(chat, monkeypatch):
    """The stop RPC may finish before the original send writes its transcript."""
    cid, rid, sending, _ = await chat.start()
    await chat.inbox(cid, **_enqueue("保留条件", "steer", run_id=rid))
    entered, release = asyncio.Event(), asyncio.Event()
    store = chat.ctx.application.conversation_store
    commit = store.replace_messages

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await commit(*args, **kwargs)

    monkeypatch.setattr(store, "replace_messages", delayed)
    try:
        await chat.call("run.cancel", run_id=rid)
        await asyncio.wait_for(entered.wait(), 5)
        await chat.inbox(cid, **_enqueue("继续处理"))
        assert chat.requests.empty()
    finally:
        release.set()
    await asyncio.wait_for(sending, 5)
    assert not (await chat.inbox(cid))["paused"]
    users, next_reply = await chat.step()
    assert users == ["初稿", "保留条件", "继续处理"]
    next_reply.set_result(_model_response("已继续"))
    await chat.settled(cid)


async def test_steering_and_followup_on_recovered_run(chat):
    cid, rid, sending, _ = await chat.start()
    pending = _enqueue("恢复后的修订", run_id=rid)
    await chat.inbox(cid, **pending)
    await chat.call("run.interrupt", run_id=rid)
    await asyncio.wait_for(sending, 5)
    recovery = asyncio.create_task(chat.call("run.recover", run_id=rid))
    _, first = await chat.step()
    successor = (await chat.inbox(cid))["run_id"]
    assert successor and successor != rid
    await chat.inbox(cid, "steer", item_id=pending["item_id"], run_id=successor)
    first.set_result(_model_response("恢复草稿"))
    users, revision = await chat.step()
    assert users[-1] == "恢复后的修订"
    await chat.inbox(cid, **_enqueue("独立任务", run_id=successor))
    revision.set_result(_model_response("已修订"))
    result = await asyncio.wait_for(recovery, 5)
    assert result["run"].id == successor
    assert result["run"].recovered_from_run_id == rid
    users, next_turn = await chat.step()
    assert users[-2:] == ["恢复后的修订", "独立任务"]
    next_turn.set_result(_model_response("完成"))
    await chat.settled(cid)
    saved = (await chat.call("conversation.get", conversation_id=cid))["messages"]
    assert _users(saved).count("恢复后的修订") == 1
    assert "恢复草稿" not in [m.content for m in saved]


async def test_stale_run_fallback_and_strict_queue_promotion(chat):
    cid, rid, sending, first = await chat.start()
    await chat.inbox(cid, **_enqueue("下一轮", run_id=rid))
    first.set_result(_model_response("首轮结束"))
    await asyncio.wait_for(sending, 5)
    users, second = await chat.step()
    assert users == ["初稿", "下一轮"]
    late = _enqueue("上一轮迟到的消息", "steer", run_id=rid)
    state = await chat.inbox(cid, **late)
    assert not state["steering"] and state["run_id"] != rid
    assert _contents(state["queue"]) == [late["content"]]
    with pytest.raises(JsonRpcError) as exc:
        await chat.inbox(cid, "steer", item_id=late["item_id"], run_id=rid)
    assert exc.value.code == INVALID_STATE
    assert (await chat.inbox(cid))["queue"] == state["queue"]
    second.set_result(_model_response("第二轮结束"))
    users, third = await chat.step()
    assert users == ["初稿", "下一轮", late["content"]]
    assert (await chat.inbox(cid))["run_id"] != state["run_id"]
    third.set_result(_model_response("已收到"))
    await chat.settled(cid)


async def test_recover_consumes_parked_steers_before_the_next_turn(chat):
    cid, rid, sending, _ = await chat.start()
    await chat.inbox(cid, **_enqueue("条件一", "steer", run_id=rid))
    await chat.inbox(cid, **_enqueue("条件二", "steer", run_id=rid))
    await chat.inbox(cid, **_enqueue("下一轮", run_id=rid))
    await chat.call("run.interrupt", run_id=rid)
    await asyncio.wait_for(sending, 5)
    recovery = asyncio.create_task(chat.call("run.recover", run_id=rid))
    users, reply = await chat.step()
    assert users[-2:] == ["条件一", "条件二"]
    assert "下一轮" not in users
    reply.set_result(_model_response("已修改"))
    await asyncio.wait_for(recovery, 5)
    users, followup = await chat.step()
    assert users[-3:] == ["条件一", "条件二", "下一轮"]
    followup.set_result(_model_response("已完成"))
    await chat.settled(cid)


async def test_retained_plan_steer_cannot_inherit_normal_permissions(chat):
    cid, rid, sending, _ = await chat.start(mode="plan")
    await chat.inbox(cid, **_enqueue("调整计划", "steer", mode="plan", run_id=rid))
    later = _enqueue("新任务", run_id=rid)
    await chat.inbox(cid, **later)
    with pytest.raises(JsonRpcError) as error:
        await chat.inbox(cid, "steer_all", run_id=rid)
    assert error.value.code == INVALID_STATE
    await chat.call("run.cancel", run_id=rid)
    await asyncio.wait_for(sending, 5)
    await chat.inbox(cid, "resume")
    users, plan = await chat.step()
    assert users[-1] == "调整计划" and "新任务" not in users
    state = await chat.inbox(cid)
    assert (await chat.call("run.get", run_id=state["run_id"]))["run"].mode == "plan"
    plan.set_result(_model_response("已调整"))
    users, ordinary = await chat.step()
    assert users[-1] == "新任务"
    state = await chat.inbox(cid)
    assert (await chat.call("run.get", run_id=state["run_id"]))["run"].mode == "normal"
    ordinary.set_result(_model_response("已完成"))
    await chat.settled(cid)


async def test_failed_followup_parks_remainder_until_resume(chat):
    cid, rid, sending, first = await chat.start()
    await chat.inbox(cid, **_enqueue("第二轮", run_id=rid))
    last = _enqueue("第三轮", run_id=rid)
    await chat.inbox(cid, **last)
    first.set_result(_model_response("已完成"))
    await asyncio.wait_for(sending, 5)
    users, second = await chat.step()
    assert users[-1] == "第二轮"
    second.set_exception(RuntimeError("offline model failure"))
    parked = await chat.settled(cid, paused=True)
    assert _contents(parked["queue"]) == ["第三轮"]
    assert chat.requests.empty()
    with pytest.raises(JsonRpcError) as exc:
        await chat.inbox(cid, "steer", run_id=rid, item_id=last["item_id"])
    assert exc.value.code == INVALID_STATE
    await chat.inbox(cid, "resume")
    users, third = await chat.step()
    assert users == ["初稿", "第二轮", "第三轮"]
    third.set_result(_model_response("第三轮完成"))
    assert not (await chat.settled(cid))["paused"]


async def test_isolation_validation_and_deletion(chat):
    cid, rid, sending, _ = await chat.start()
    other, other_run, other_send, reply = await chat.start("独立会话")
    item = _enqueue("文件任务", run_id=rid, delivery_requirement={"path": "a.txt"})
    await chat.inbox(cid, **item)
    for args in (
        dict(action="steer", item_id=item["item_id"], run_id=other_run),
        dict(action="steer", item_id=item["item_id"], run_id=rid),
        dict(action="steer_all", run_id=rid),
        {**item, "content": "标识冲突"},
        _enqueue("  ", run_id=rid),
        _enqueue("x", "unknown", run_id=rid),
        _enqueue("x", run_id=rid, delivery_requirement={"path": "../x"}),
    ):
        with pytest.raises(JsonRpcError) as exc:
            await chat.inbox(cid, **args)
        assert exc.value.code in (-32602, INVALID_STATE)
    with pytest.raises(JsonRpcError):
        await chat.inbox(other, "remove", item_id=item["item_id"])
    saved = await chat.inbox(cid)
    assert saved["queue"][0]["verified"] and not saved["steering"]
    edited = await chat.inbox(cid, "edit", item_id=item["item_id"], content="文本")
    assert not edited["queue"][0].get("verified")
    await chat.inbox(cid, "steer", run_id=rid, item_id=item["item_id"])
    assert not (await chat.inbox(other))["steering"]
    await chat.inbox(cid, **_enqueue("删除时不能启动", run_id=rid))
    await chat.call("conversation.delete", conversation_id=cid)
    await asyncio.wait_for(sending, 5)
    with pytest.raises(JsonRpcError) as exc:
        await chat.inbox(cid)
    assert exc.value.code == RESOURCE_NOT_FOUND
    reply.set_result(_model_response("互不影响"))
    assert (await asyncio.wait_for(other_send, 5))["content"] == "互不影响"
    assert chat.requests.empty()


def _backup(source, target):
    with (
        closing(sqlite3.connect(source)) as src,
        closing(sqlite3.connect(target)) as dst,
    ):
        src.backup(dst)


@pytest.mark.parametrize("automatic", [False, True])
async def test_reopen_inflight_database_never_requeues_admitted_input(
    make_app,  # noqa: F811
    tmp_path,
    automatic,
):
    # Snapshot during inference, then boot from those exact SQLite pages.
    # A clean shutdown of the test fixture must not supply a terminal receipt.
    snapshot = tmp_path / "inflight.db"
    async with _host(make_app) as chat:
        cid, rid, sending, first = await chat.start()
        expected = ["初稿"]
        if automatic:
            await chat.inbox(cid, **_enqueue("自动追问", run_id=rid))
            first.set_result(_model_response("其他内容"))
            await asyncio.wait_for(sending, 5)
            _, first = await chat.step()
            rid = (await chat.inbox(cid))["run_id"]
            expected.append("自动追问")
        await chat.inbox(cid, **_enqueue("按三人", "steer", run_id=rid))
        first.set_result(_model_response("初步结果"))
        users, _ = await chat.step()
        expected.append("按三人")
        assert users == expected
        await chat.inbox(cid, **_enqueue("尚未处理", run_id=rid))
        path = chat.ctx.application.conversation_store.database_path
        _backup(path, snapshot)
        await chat.call("run.interrupt", run_id=rid)
        await asyncio.wait_for(sending, 5)

    _backup(snapshot, path)
    async with _host(make_app) as reopened:
        status = await reopened.settled(cid, paused=True)
        assert _contents(status["queue"]) == ["尚未处理"]
        assert not status["steering"]
        assert (await reopened.call("run.get", run_id=rid))[
            "run"
        ].status == "interrupted"
        await reopened.ctx.application.conversation_store.reconcile_inputs()
        saved = (await reopened.call("conversation.get", conversation_id=cid))[
            "messages"
        ]
        assert _users(saved) == expected
        await reopened.inbox(cid, "resume")
        users, final = await reopened.step()
        assert users == [*expected, "尚未处理"]
        final.set_result(_model_response("完成"))
        await reopened.settled(cid)
