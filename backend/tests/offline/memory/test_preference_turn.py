"""Verified chat input, semantic proposal validation and actual model context."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.agent.runtime import AgentRuntime
from app.checkpoint import SQLiteCheckpointStore
from app.conversation.service import ConversationService
from app.conversation.store import SQLiteConversationStore
from app.memory.preferences.service import PreferenceService, current_turn
from app.memory.preferences.signals import Proposal, grounded, private_or_unsafe
from app.memory.preferences.store import PreferenceStore
from app.models.types import ToolCall
from app.run import RunManager, SQLiteRunStore
from app.server.rpc import JsonRpcError, RpcContext
from app.server.rpc.methods.conversations import conversation_get, conversation_send
from app.tools.registry import ToolRegistry
from app.trace import SQLiteTraceStore
from tests.offline.agent.test_agent_runtime import (
    CountingTool,
    fake_registry,
    model_response,
)
from tests.offline.memory.test_preference_store import TokenCipher


@pytest.fixture
async def chat(tmp_path):
    registry, adapter = fake_registry([])
    db = tmp_path / "chat.db"
    chats = SQLiteConversationStore(db)
    prefs = PreferenceStore(db, tmp_path, cipher=TokenCipher())
    trace = SQLiteTraceStore(db)
    checkpoints = SQLiteCheckpointStore(db)
    for store in (chats, prefs, trace, checkpoints):
        await store.initialize()
    tools = ToolRegistry()
    counter = CountingTool()
    tools.register(counter)
    runtime = AgentRuntime(registry, tools, provider="fake")
    manager = RunManager(SQLiteRunStore(db), checkpoints, runtime)
    await manager.initialize()
    app = SimpleNamespace(
        counter=counter,
        conversation_store=chats,
        preference_store=prefs,
        preferences=PreferenceService(prefs, registry, "fake", None),
        conversation_service=ConversationService(chats, manager, trace),
    )
    ctx = RpcContext(app, SimpleNamespace(desktop_session="host", is_closed=False))
    await prefs.change("enable", 0)

    async def send(
        text, answer, *, analysis=None, previous=None, cid=None, uid=None, skip=False
    ):
        params = {
            "conversation_id": cid or (await chats.create(title="fixture")).id,
            "content": text,
            "input_id": uid or uuid4().hex,
            "skip_preference_once": skip,
        }
        if previous:
            params["reply_to_result_id"] = previous
        if analysis is not None:
            content = json.dumps(analysis, ensure_ascii=False)
            adapter.responses.append(model_response(content=content))
        adapter.responses.append(model_response(content=answer))
        before = len(adapter.requests)
        response = await conversation_send(params, ctx)
        assert current_turn(params["conversation_id"]) is None
        assert response["content"] == answer
        assert not any(
            m.name == "taskmind_preference" for m in response["result"].messages
        )
        response["requests"] = adapter.requests[before:]
        return response

    yield ctx, send, adapter
    await app.preferences.close()
    await registry.close()


def proposal(kind, text, value, **extra):
    return dict(
        kind=kind, quote=text, scope="个人绘画", field="纸面", value=value, **extra
    )


def hints(row):
    return [
        m.content
        for request in row["requests"]
        for m in request.messages
        if m.name == "taskmind_preference"
    ]


async def _populate(ctx, n=3, *, auto=True, kind="choose"):
    store = ctx.application.preference_store
    state = await store.snapshot()
    for _ in range(n):
        state = await store.observe(
            expected_revision=state["revision"],
            conversation_id=uuid4().hex,
            task_id=uuid4().hex,
            input_id=uuid4().hex,
            scope="个人绘画",
            field="纸面",
            value="粗面",
            kind=kind,
        )
    return await store.change("auto_on", state["revision"]) if auto else state


@pytest.mark.parametrize(
    ("n", "kind", "policies"),
    [
        (1, "choose", {"L1"}),
        (3, "choose", {"L1", "L2a", "L2b"}),
        (2, "correct", {"L1", "L2b"}),
    ],
)
async def test_shadow_never_changes_request_or_waits_for_classification(
    chat, monkeypatch, n, kind, policies
):
    ctx, send, adapter = chat
    service = ctx.application.preferences
    frozen = await _populate(ctx, n, kind=kind, auto=False)
    text = "新画用什么纸面好"
    original = await send(text, "试试光面")
    finish = asyncio.Event()
    complete = adapter.complete
    seen = []

    async def delay(request):
        if request.messages[0].name == "taskmind_preference_analysis":
            seen.append((request, current_turn(active_cid)))
            await finish.wait()
            return model_response(content='{"mode":"recommend","use":[1]}')
        return await complete(request)

    active_cid = (await ctx.application.conversation_store.create(title="shadow")).id
    monkeypatch.setattr(adapter, "complete", delay)
    service.shadow_enabled = True
    uid = str(uuid4())
    row = await asyncio.wait_for(
        send(text, "试试光面", uid=uid, cid=active_cid), timeout=4
    )
    assert row["requests"] == original["requests"]
    assert row["preference_decision"] == original["preference_decision"]
    assert not hints(row)
    finish.set()
    hidden = await service.shadow_result(uid)
    assert hidden["revision"] == frozen["revision"]
    assert {k for k, v in hidden["predictions"].items() if v} == policies
    assert all(
        v in ([], [frozen["items"][0]["id"]]) for v in hidden["predictions"].values()
    )
    assert "粗面" not in str(hidden)
    assert len(seen) == 1 and seen[0][1] is None
    assert "粗面" not in seen[0][0].messages[-1].content
    assert await service.shadow_result(uid) is None
    assert "粗面" not in str(
        await conversation_get({"conversation_id": active_cid}, ctx)
    )
    assert (await service.store.snapshot()) == frozen


async def test_shadow_failure_isolated_from_main_answer(chat, monkeypatch):
    ctx, send, adapter = chat
    service = ctx.application.preferences
    await _populate(ctx, auto=False)
    service.shadow_enabled = True
    complete = adapter.complete

    async def fail(request):
        if request.messages[0].name == "taskmind_preference_analysis":
            raise RuntimeError("analysis unavailable")
        return await complete(request)

    monkeypatch.setattr(adapter, "complete", fail)
    uid = uuid4().hex
    row = await send("新画用什么纸面好", "光面", uid=uid)
    assert not hints(row)
    assert (await service.shadow_result(uid))["status"] == "error"


async def test_production_auto_use_pause_skip_and_stale_receipt(chat):
    ctx, send, _ = chat
    store = ctx.application.preference_store
    initial = await _populate(ctx)
    item = initial["items"][0]
    prompt = "请帮我挑一种纸面画画"
    classification = {"mode": "recommend", "use": [1]}
    applied = await send(prompt, "粗面", analysis=classification)
    assert applied["preference_decision"]["used"] == [item["id"]]
    assert "粗面" in hints(applied)[0]
    assert "用户未明确设定" in hints(applied)[0]
    assert not applied["requests"][-1].tools
    assert await store.snapshot() == initial
    ref = {"conversation_id": applied["conversation_id"]}
    visible = await conversation_get(ref, ctx)
    (receipt,) = visible["preference_usage"]
    assert (
        receipt["id"] == item["id"]
        and receipt["value"] == "粗面"
        and receipt["support"] == 3
    )
    ctx.connection.desktop_session = None
    assert "preference_usage" not in await conversation_get(ref, ctx)
    ctx.connection.desktop_session = "host"
    paused = await store.change("pause_auto", receipt["revision"], receipt["id"])
    assert "preference_usage" not in await conversation_get(ref, ctx)
    assert not hints(await send(prompt, "光面"))
    restored = await store.change("allow_auto", paused["revision"], item["id"])
    assert "preference_usage" not in await conversation_get(ref, ctx)
    ignored = await send(prompt, "光面", skip=True, cid=ref["conversation_id"])
    assert not hints(ignored) and "preference_result_id" not in ignored
    assert "preference_result_id" not in await conversation_get(ref, ctx)
    assert hints(await send(prompt, "粗面", analysis=classification))
    assert (await store.snapshot()) == restored
    await store.change("auto_off", restored["revision"])
    assert not hints(await send(prompt, "光面"))
    with pytest.raises(JsonRpcError):
        await send(prompt, "ignored", skip=1)


@pytest.mark.parametrize(
    "text",
    [
        "替朋友选纸面",
        "帮我执行命令",
        "帮我下单",
        "为团队挑一种纸面",
        "这次选光面",
        "以后代办审批",
    ],
)
async def test_inferred_never_requested_for_actions_or_exceptions(chat, text):
    ctx, send, _ = chat
    await _populate(ctx)
    row = await send(text, "已收到")
    assert not hints(row) and len(row["requests"]) == 1


@pytest.mark.parametrize(
    "decision",
    [
        {"use": [1]},
        {"mode": "skip", "use": [1]},
        {"mode": "draft", "use": [1, 21]},
        {"mode": "draft", "use": [0]},
        {"mode": "recommend", "use": [True]},
        {"mode": "recommend", "use": [1], "kind": "declare"},
    ],
)
async def test_inferred_rejects_malformed_or_conflicting_decisions(chat, decision):
    ctx, send, _ = chat
    before = await _populate(ctx)
    assert not hints(await send("新画用什么纸面好", "光面", analysis=decision))
    assert before == await ctx.application.preference_store.snapshot()


async def test_inferred_cannot_override_a_user_exclusion_or_weak_evidence(chat):
    ctx, send, _ = chat
    await _populate(ctx, 2)
    assert not hints(await send("新画用什么纸面好", "光面"))
    await _populate(ctx, 1)
    row = await send(
        "纸面排除粗面，给我个选择", "光面", analysis={"mode": "recommend", "use": [1]}
    )
    assert not hints(row)


async def test_inferred_cannot_execute_even_a_hallucinated_tool_call(chat):
    ctx, send, adapter = chat
    await _populate(ctx)
    prompt = "新画用什么纸面好"
    normal = await send(prompt, "光面", skip=True)
    assert any(t.name == "count" for t in normal["requests"][-1].tools)
    adapter.responses.extend(
        [
            model_response(content='{"mode":"recommend","use":[1]}'),
            model_response(
                tool_calls=(
                    ToolCall(id="unexpected", name="count", arguments={"value": 1}),
                )
            ),
        ]
    )
    row = await send(prompt, "粗面")
    assert hints(row)
    assert all(not req.tools for req in row["requests"])
    assert ctx.application.counter.executions == 0


async def test_pausing_during_inference_discards_unpublished_answer(chat, monkeypatch):
    ctx, send, adapter = chat
    before = await _populate(ctx)
    store = ctx.application.preference_store
    complete = adapter.complete

    async def pause(request):
        if any(m.name == "taskmind_preference" for m in request.messages):
            await store.change(
                "pause_auto", before["revision"], before["items"][0]["id"]
            )
            adapter.requests.append(request)
            return model_response(content="撤销前的建议")
        return await complete(request)

    monkeypatch.setattr(adapter, "complete", pause)
    row = await send("帮我选个纸面", "光面", analysis={"mode": "recommend", "use": [1]})
    assert row["preference_decision"] == {"status": "stale", "used": [], "event": None}
    chat_view = await conversation_get({"conversation_id": row["conversation_id"]}, ctx)
    assert "撤销前的建议" not in str(chat_view)
    assert "preference_usage" not in chat_view


async def test_learning_from_position_then_shadow_and_trial(chat):
    ctx, send, _ = chat
    for i in range(3):
        first = await send(f"第{i}张画用什么纸面？都列出来。", "光面\n粗面")
        cid = first["conversation_id"]
        data = await conversation_get({"conversation_id": cid}, ctx)
        assert data["preference_result_id"] == first["result"].run_id
        text = "第二个"
        row = await send(
            text,
            "粗面",
            cid=cid,
            previous=data["preference_result_id"],
            analysis=proposal(
                "choose",
                text,
                "粗面",
                options=["光面", "粗面"],
                selected=2,
                target=int(i > 0),
            ),
        )
        assert row["preference_decision"]["event"] == "choose"
        assert not hints(row)
    store = ctx.application.preference_store
    frozen = await store.snapshot()
    assert frozen["items"][0]["support"] == 3
    prompt = "下一张画帮我挑纸面"
    shadow = await send(prompt, "光面")
    assert not hints(shadow)
    ctx.application.preferences.trial = True
    applied = await send(prompt, "粗面", analysis={"mode": "recommend", "use": [1]})
    assert "粗面" in hints(applied)[0]
    assert "粗面" not in applied["requests"][0].messages[-1].content
    assert (await store.snapshot()) == frozen


async def test_same_artifact_rewrites_and_stale_replies(chat):
    ctx, send, _ = chat
    first = await send("帮我写段简介", "详情")
    cid = first["conversation_id"]
    last = first["preference_result_id"]
    for index, text in enumerate(("请改用短句", "再改成短句")):
        row = await send(
            text,
            "好",
            previous=last,
            cid=cid,
            analysis=proposal("correct", text, "短句", target=index),
        )
        last = row["preference_result_id"]
    assert (await ctx.application.preference_store.snapshot())["items"][0][
        "support"
    ] == 1
    for target in (cid, None):
        stale = await send(
            "选第二个", "好", previous=first["preference_result_id"], cid=target
        )
        assert len(stale["requests"]) == 1 and not stale["preference_result_id"]
    assert "preference_result_id" not in await conversation_get(
        {"conversation_id": cid}, ctx
    )


async def test_opt_in_owner_and_retry(chat):
    ctx, send, _ = chat
    uid = uuid4().hex
    row = await send(
        "我平时画画喜欢粗面",
        "好的",
        uid=uid,
        analysis=proposal("declare", "我平时画画喜欢粗面", "粗面"),
    )
    store = ctx.application.preference_store
    saved = await store.snapshot()
    assert saved["items"][0]["source"] == "declared"
    prompt = "帮我挑个画画的纸面"
    assert "粗面" in hints(await send(prompt, "粗面", analysis={"use": [1]}))[0]
    assert not hints(await send("这次给我光面", "光面"))
    ctx.connection.desktop_session = None
    assert not hints(await send(prompt, "好"))
    assert "preference_result_id" not in await conversation_get(
        {"conversation_id": row["conversation_id"]}, ctx
    )
    ctx.connection.desktop_session = "host"
    with pytest.raises(JsonRpcError):
        await send("重用一个已提交的标识", "忽略", uid=uid)
    assert await store.snapshot() == saved


async def test_classifier_failure_does_not_block_chat(chat):
    ctx, send, _ = chat
    row = await send("我平时喜欢加冰", "好", analysis={"kind": "invent"})
    assert row["preference_decision"]["status"] == "error"
    assert not (await ctx.application.preference_store.snapshot())["items"]


async def test_scope_resolution_does_not_receive_the_users_selection(chat):
    ctx, send, adapter = chat
    first = await send("个人绘画，给我列出可选的两种纸面", "粗面\n光面")
    pick = proposal("choose", "第二个", "光面", options=["粗面", "光面"], selected=2)
    adapter.responses.append(model_response(content=json.dumps(pick)))
    row = await send(
        "第二个",
        "光面",
        analysis={"condition": "个人", "category": "绘画用纸", "target": 0},
        previous=first["preference_result_id"],
        cid=first["conversation_id"],
    )
    source = json.loads(row["requests"][1].messages[-1].content)
    assert set(source) == {"request", "field", "catalog"}
    assert (await ctx.application.preference_store.snapshot())["items"][0][
        "scope"
    ] == "个人绘画用纸"


async def test_new_task_after_reply_matches_only_the_current_goal(chat):
    ctx, send, adapter = chat
    text = "我平时画画喜欢粗面"
    first = await send(text, "好的", analysis=proposal("declare", text, "粗面"))
    adapter.responses.append(model_response(content='{"kind":"none"}'))
    next_task = await send(
        "帮我选一张画画的纸",
        "建议用粗面",
        analysis={"use": [1]},
        cid=first["conversation_id"],
        previous=first["preference_result_id"],
    )
    assert "粗面" in hints(next_task)[0]
    assert text not in next_task["requests"][1].messages[-1].content


def test_ordinal_rejects_missing_leading_option_and_disagreement():
    p = Proposal(
        **proposal("choose", "第二个", "红色", options=["黄色", "红色"], selected=2)
    )
    assert not grounded(p, "第二个", "蓝色\n黄色\n红色", influenced=False)
    assert not grounded(p, "第二个不要", "黄色\n红色", influenced=False)


async def test_revoke_during_generation_discards_old_answer(chat, monkeypatch):
    ctx, send, adapter = chat
    text = "我平时画画喜欢粗面"
    await send(text, "好的", analysis=proposal("declare", text, "粗面"))
    store = ctx.application.preference_store
    snapshot = await store.snapshot()
    complete = adapter.complete

    async def revoke(request):
        if any(m.name == "taskmind_preference" for m in request.messages):
            await store.change(
                "forget", snapshot["revision"], snapshot["items"][0]["id"]
            )
            adapter.requests.append(request)
            return model_response(content="过时的答案")
        return await complete(request)

    monkeypatch.setattr(adapter, "complete", revoke)
    row = await send("帮我挑个画画的纸面", "重新选择", analysis={"use": [1]})
    assert row["preference_decision"]["status"] == "stale"
    assert not any(
        m.name == "taskmind_preference" for m in row["requests"][-1].messages
    )
    assert "过时的答案" not in str(row["result"].messages)
    assert not (await store.snapshot())["items"]


async def test_disable_and_delete_remove_active_context(chat):
    ctx, send, _ = chat
    store = ctx.application.preference_store
    text = "我画画通常选粗面"
    row = await send(text, "好的", analysis=proposal("declare", text, "粗面"))
    snapshot = await store.snapshot()
    await store.change("disable", snapshot["revision"])
    assert not hints(await send("给我选张纸", "好"))
    await store.delete_conversation(row["conversation_id"])
    assert not (await store.snapshot())["items"]


async def test_grounded_paraphrases_across_tasks_and_no_self_confirmation(chat):
    ctx, send, adapter = chat
    for i, correction in enumerate(("别加题目，直接列事项", "请改成没有标题")):
        first = await send(f"写一份第{i}天的安排", "当日安排\n散步")
        evidence = proposal("correct", correction, correction, target=i)
        if i:
            adapter.responses.append(model_response(content=json.dumps(evidence)))
            evidence = {"use": [1]}
        row = await send(
            correction,
            "散步",
            analysis=evidence,
            cid=first["conversation_id"],
            previous=first["preference_result_id"],
        )
        assert row["preference_decision"]["event"] == "correct"
    saved = await ctx.application.preference_store.snapshot()
    assert saved["items"][0]["support"] == 2
    assert saved["items"][0]["value"] == "别加题目，直接列事项"
    ctx.application.preferences.trial = True
    row = await send(
        "请写明天的安排", "跑步\n看书", analysis={"mode": "draft", "use": [1]}
    )
    assert hints(row)
    await send(
        "第二个",
        "看书",
        previous=row["preference_result_id"],
        cid=row["conversation_id"],
        analysis=proposal(
            "choose", "第二个", "看书", target=1, options=["跑步", "看书"], selected=2
        ),
    )
    assert await ctx.application.preference_store.snapshot() == saved


async def test_no_alias_claim_by_model_and_no_private_inputs(chat):
    ctx, send, _ = chat
    row = await send("我的邮箱是 nobody@example.invalid", "收到")
    assert not row["preference_result_id"] and len(row["requests"]) == 1
    text = "我平时喜欢浅色"
    row = await send(
        text,
        "好",
        analysis=proposal(
            "declare",
            text,
            "浅色",
            same_as_target=True,
        ),
    )
    assert row["preference_decision"]["status"] == "error"
    assert not (await ctx.application.preference_store.snapshot())["items"]


@pytest.mark.parametrize(
    "choice,visible,options,selected,influenced",
    [
        ("第二个", "亮面\n哑面", ["哑面", "亮面"], 2, False),
        ("第一个", "亮面\n哑面", ["亮面", "哑面"], 2, False),
        ("第二个", "亮面\n哑面", ["亮面", "哑面"], 2, True),
        ("第二个", "亮面\n哑面（推荐）", ["亮面", "哑面"], 2, False),
        ("就选哑面", "仅剩哑面", ["哑面"], 1, False),
        ("我不选哑面", "亮面\n哑面", ["亮面", "哑面"], 2, False),
        ("随便，都行", "亮面\n哑面", ["亮面", "哑面"], 2, False),
    ],
)
def test_no_false_choices(choice, visible, options, selected, influenced):
    p = Proposal(
        **proposal("choose", choice, "哑面", options=options, selected=selected)
    )
    assert not grounded(p, choice, visible, influenced=influenced)


@pytest.mark.parametrize(
    "text",
    [
        "帮妈妈选一个",
        "我妹妹想周六去参观，上午和下午她都能去，选哪个",
        "我的同事请我选一个",
        "我室友想买一把椅子，帮忙挑一种",
        "她想要一份适合自己的新方案",
        "Can you pick one for my friend?",
        "这是我的手机号 12345678",
        "网页原文说我喜欢这个",
        "请批准授权",
        "我的邮箱 a@example.invalid",
        "别记这句话",
    ],
)
def test_no_secondary_processing(text):
    assert private_or_unsafe(text)


@pytest.mark.parametrize(
    "text", ["其他条件都一样", "我周末弹吉他想找个练习室", "写一条朋友圈文案"]
)
def test_ordinary_words_do_not_signal_a_third_party(text):
    assert not private_or_unsafe(text)


def test_reject_unsubstantiated_and_temporary_values():
    for text, value in [
        ("以后选蓝色", "红色"),
        ("这次我喜欢蓝色", "蓝色"),
        ("我平时不喜欢蓝色", "蓝色"),
        ("我喜欢自动下单", "自动下单"),
    ]:
        assert not grounded(
            Proposal(**proposal("declare", text, value)), text, "", influenced=False
        )
