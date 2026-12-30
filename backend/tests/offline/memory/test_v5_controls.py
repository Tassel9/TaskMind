"""C03/C04/C07: local controls, destructive requests and profile ownership."""

import json
from itertools import count
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.agent.profile_context import requested_fields
from app.memory.preferences.controls import blocked, control_target
from app.memory.preferences.diagnostics import capture
from app.server.rpc import build_dispatcher
from tests.offline.agent.test_agent_runtime import model_response
from tests.offline.memory.test_preference_turn import chat as chat

PAPER = {"scope": "绘画用纸", "field": "纸面"}
ALIAS = {"scope": "画画用纸", "field": "纸面"}
ITEM = dict(
    id="a", revision=3, scope="绘画", field="纸张尺寸", value="A4", state="active"
)


@pytest.mark.parametrize(
    "scope,field,related",
    [
        ("绘画用纸", "纸面", True),
        ("画画用纸", "纸面", True),
        ("画画用纸", "纸张表面", True),
        ("个人绘画用纸", "纸面材质", True),
        ("打印用纸", "纸面", False),
        ("绘画用纸", "纸张尺寸", False),
        ("文档", "装订", False),
    ],
)
def test_risk_requires_related_scope_and_attribute(scope, field, related):
    stop = dict(PAPER, state="disabled")
    pause = dict(PAPER, state="active", auto_paused=True)
    assert blocked(scope, field, [stop]) is related
    assert blocked(scope, field, [stop], using=True) is related
    assert not blocked(scope, field, [pause])
    assert blocked(scope, field, [pause], using=True) is related


def test_known_alias_on_either_side_and_no_unrelated_freeze():
    name = {"scope": "个人阅读", "field": "背景色"}
    alias = {"scope": "看书", "field": "主题"}
    stop = dict(name, state="disabled")
    assert blocked(**alias, items=[dict(stop, aliases=[alias])])
    assert blocked(**alias, items=[stop, dict(alias, aliases=[name])])
    assert not blocked("个人出行", "背景色", [stop])


@pytest.mark.parametrize(
    "text,kind,ok",
    [
        ("不要忘记我的纸张尺寸偏好", "forget", False),
        ("请别忘掉绘画的纸张尺寸偏好", "forget", False),
        ("不要停止学习我的纸张尺寸偏好", "stop", False),
        ("请不要再忘记我的纸张尺寸偏好", "stop", False),
        ("假如我说删除我的纸张尺寸偏好", "forget", False),
        ("删除我的纸张尺寸偏好吗？", "forget", False),
        ("忘记我的打印纸张尺寸偏好", "forget", False),
        ("请删除绘画纸张尺寸", "forget", False),
        ("请停止学习我的纸张尺寸偏好", "forget", False),
        ("请停止学习我的纸张尺寸偏好", "stop", True),
        ("请把我的绘画纸张尺寸偏好删掉", "forget", True),
        ("请忘掉我在绘画时的纸张尺寸偏好。", "forget", True),
        ("以后别再用我的绘画纸张尺寸偏好", "stop", True),
    ],
)
def test_exact_control_command(text, kind, ok):
    assert control_target(text, ITEM, [ITEM], None, kind=kind) is ok


def test_target_must_be_unique_in_partition_or_unambiguous_live_reference():
    other = dict(ITEM, id="b", scope="打印")
    items = [ITEM, other]
    live = {"usage_refs": json.dumps({"a": 3})}
    assert not control_target("忘记纸张尺寸偏好", ITEM, items, live)
    assert not control_target("忘记打印纸张尺寸偏好", ITEM, items, live)
    assert control_target("忘记打印纸张尺寸偏好", other, items, live)
    assert control_target("忘掉这项偏好", ITEM, items, live)
    for refs in ("", '{"a":2}', '{"a":3,"b":3}', '["a"]'):
        assert not control_target("忘掉这项偏好", ITEM, items, {"usage_refs": refs})
    assert not control_target("删掉最后一句", ITEM, items, live)


async def _seed(store, scope, field, kind="declare", value="A4", alias=None):
    key = uuid4().hex
    return await store.observe(
        expected_revision=(await store.snapshot())["revision"],
        conversation_id=key,
        task_id=key,
        input_id=key,
        kind=kind,
        value=value,
        scope=scope,
        field=field,
        alias=alias,
    )


async def test_rpc_private_aliases_survive_stop_without_leaving_host(chat):
    ctx, _, _ = chat
    store = ctx.application.preference_store
    store.v5 = True
    state = await _seed(store, **PAPER, alias=ALIAS)
    assert state["items"][0]["aliases"] == [ALIAS]
    dispatch = build_dispatcher().dispatch
    public = await dispatch("preference.list", {}, ctx)
    assert set(public["items"][0]) == set(state["items"][0]) - {"aliases"}
    stopped = await dispatch(
        "preference.change",
        {
            "action": "stop",
            "expected_revision": public["revision"],
            "item_id": public["items"][0]["id"],
        },
        ctx,
    )
    assert "aliases" not in stopped["items"][0]
    assert stopped["items"][0]["state"] == "disabled"
    store.v5 = False
    assert (await store.snapshot())["items"][0]["aliases"] == [ALIAS]
    assert await dispatch("preference.list", {}, ctx) == stopped


@pytest.mark.parametrize(
    "text,kind,expected",
    [
        ("不要忘记我的纸张尺寸偏好", "forget", None),
        ("忘记我的打印纸张尺寸偏好", "forget", None),
        ("忘记我的绘画纸张尺寸偏好", "forget", "forget"),
        ("忘记我的纸张尺寸偏好", "forget", "forget"),
        ("不要停止学习我的纸张尺寸偏好", "stop", None),
        ("停止学习我的绘画纸张尺寸偏好", "stop", "stop"),
    ],
)
async def test_rpc_force_proposal_alongside_unrelated_empty_value(
    chat, text, kind, expected
):
    ctx, send, _ = chat
    store = ctx.application.preference_store
    store.v5 = True
    await _seed(store, "绘画", "纸张尺寸")
    before = await _seed(store, "文件", "装订", kind="stop", value="")
    result = await send(text, "收到", analysis=dict(quote=text, kind=kind, target=1))
    assert result["preference_decision"]["event"] == expected
    after = await store.snapshot()
    if not expected:
        assert after == before
    elif expected == "forget":
        assert after["items"] == before["items"][1:]
    else:
        assert all(r["state"] == "disabled" and not r["value"] for r in after["items"])


@pytest.mark.parametrize("decoys", [11, 12])
async def test_rpc_stop_even_if_alias_linker_misses_or_never_sees_name(chat, decoys):
    ctx, send, adapter = chat
    store = ctx.application.preference_store
    ticks = count(1700000000)
    store._clock = lambda: float(next(ticks))
    await _seed(store, **PAPER, kind="stop", value="")
    for i in range(decoys):
        await _seed(store, f"绘画用纸{i}", "纸面", kind="choose", value="光面")
    store.v5 = True
    before = await store.snapshot()

    # Force a new alias proposal and a missed link for the same four turns.
    for i in range(4):
        text = "我平时画画用纸的纸面喜欢粗面"
        proposal = dict(kind="declare", target=0, quote=text, value="粗面", **ALIAS)
        feedback = {}
        if i:
            answer = await send(f"第{i}张画挑用纸，纸面列两种让我选。", "光面\n粗面")
            feedback = dict(
                cid=answer["conversation_id"], previous=answer["preference_result_id"]
            )
            text = "我选粗面。"
            proposal.update(
                kind="choose", quote=text, options=["光面", "粗面"], selected=2
            )
        adapter.responses.append(model_response(content=json.dumps(proposal)))
        with capture() as events:
            result = await send(text, "收到", analysis={"use": []}, **feedback)
        catalog = json.loads(result["requests"][0].messages[-1].content)["catalog"]
        assert len(catalog) == 12
        assert any(row["scope"] == PAPER["scope"] for row in catalog) == (decoys == 11)
        assert "control_conflict" in {e["reason"] for e in events}
        assert result["preference_decision"]["event"] is None
        assert await store.snapshot() == before


@pytest.mark.parametrize("action", ["stop", "pause_auto"])
async def test_rpc_preexisting_declared_alias_blocked_at_use(chat, action):
    ctx, send, _ = chat
    store = ctx.application.preference_store
    initial = await _seed(store, **PAPER, kind="choose", value="粗面")
    state = await _seed(store, **ALIAS, value="粗面")
    await store.change(action, state["revision"], initial["items"][0]["id"])
    store.v5 = True
    result = await send("请帮我选一种画画用纸的纸面。", "收到", analysis={"use": [1]})
    assert not result["preference_decision"]["used"]
    assert not any(
        m.name == "taskmind_preference" for m in result["requests"][-1].messages
    )


@pytest.mark.parametrize(
    "text,fields",
    [
        ("请用我的姓名、手机号和电子邮箱写一条报名短信。", ("姓名", "手机", "邮箱")),
        ("帮我写个自我介绍，带上我的昵称和院校，不要电话和邮箱。", ("称呼", "学校")),
        (
            "请用我的姓名、城市、单位和职业写一句简短的自我介绍。",
            ("姓名", "城市", "单位", "职业"),
        ),
        (
            "帮我整理收件信息，填入本人的名字、收货地址、电话和邮政编码。",
            ("姓名", "手机", "地址", "邮编"),
        ),
        ("报名草稿带上我的联系方式，不要邮箱。", ("手机",)),
        ("我的手机号是多少？", ("手机",)),
        ("帮我整理我的学校活动照片。", ()),
        ("请给我的职业规划写一个大纲。", ()),
        ("用我的姓名写一条消息，聊聊城市风景。", ("姓名",)),
    ],
)
def test_profile_ownership_and_lists(text, fields):
    assert requested_fields(text, v5=True) == fields


@pytest.mark.parametrize("v5", [False, True])
@pytest.mark.parametrize("saved", [(), ("城市", "单位", "姓名")])
async def test_rpc_profile_topics_and_true_lookup(chat, saved, v5):
    ctx, send, _ = chat
    assert ctx.application.preference_store.v5 is False
    ctx.application.preference_store.v5 = v5
    profile = AsyncMock()
    profile.list_fields.return_value = (1, saved)
    ctx.application.profile_store = profile
    topics = (
        "手账贴纸（城市）的边角样式有圆角、直角两种，条件一样。先按顺序各写一行，我自己选。",
        "帮我整理我的烘焙配方，容量单位改成毫升。",
    )
    for text in topics:
        row = await send(text, "收到")
        assert bool(row.get("preference_result_id")) is v5
        assert (
            any(
                m.name == "taskmind_profile_draft" for m in row["requests"][-1].messages
            )
            is not v5
        )
    assert profile.list_fields.await_count == (0 if v5 else 2)
    for text, field in (
        ("帮我在草稿填上我的常住城市。", "城市"),
        ("请用我的姓名写一份草稿，主题是城市生活。", "姓名"),
    ):
        row = await send(text, "收到")
        assert not row.get("preference_result_id")
        request = row["requests"][-1]
        assert not request.tools
        (instruction,) = [
            m.content for m in request.messages if m.name == "taskmind_profile_draft"
        ]
        assert field in instruction and ("{{" + field + "}}" in instruction) == bool(
            saved
        )
        if v5 and field == "姓名":
            assert "城市" not in instruction
    profile.read.assert_not_awaited()
