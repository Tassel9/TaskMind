"""D1 and D2 run isolation, evidence and delivery tests."""

import asyncio
from uuid import uuid4

import pytest

from app.agent.decision_context import bind, current, describe
from app.memory.preferences.diagnostics import capture
from app.models.types import MessageRole
from tests.offline.memory.test_preference_turn import chat  # noqa: F401

QUESTION = (
    "我个人听歌用的耳机，佩戴方式有半入耳式和入耳式。"
    "按顺序每行列出一个选项名供我自己挑，不做推荐。"
)


@pytest.mark.parametrize(
    ("policy", "hint", "tools"),
    [
        ("off", False, True),
        ("shadow", False, True),
        ("neutral", True, True),
        ("restrict", False, False),
        ("render", True, False),
    ],
)
async def test_rendering_is_observation_only(chat, policy, hint, tools):  # noqa: F811
    ctx, send, _ = chat
    app = ctx.application
    assert app.conversation_service.decision_policy == "off"
    app.conversation_service.decision_policy = policy
    cid = (await app.conversation_store.create(title="test")).id
    before = await app.preference_store.snapshot()
    with capture() as log:
        row = await send(QUESTION, "这是模型的实际答复", cid=cid, skip=True)
    assert len(row["requests"]) == 1
    request = row["requests"][0]
    assert bool(request.tools) == tools
    extra = [m for m in request.messages if m.name == "taskmind_neutral"]
    assert len(extra) == int(hint)
    assert all(m.role is MessageRole.USER and "入耳式" not in m.content for m in extra)
    saved = await app.conversation_store.load_messages(cid)
    assert [m.content for m in saved] == [QUESTION, "这是模型的实际答复"]
    assert not any(m.name == "taskmind_neutral" for m in saved)
    assert before == await app.preference_store.snapshot()
    assert current(cid, QUESTION) is None
    assert any(d["stage"] == "decision_scope" for d in log) == (policy != "off")
    assert "入耳式" not in str(log)
    if hint:
        assert next(d for d in log if d["stage"] == "neutral_result")[
            "metrics"
        ] == dict(delivered=True, renderable=True, identical=False)
    after = await send("请替我选一个。", "半入耳式", cid=cid, skip=True)
    assert after["requests"][0].tools
    assert not any(m.name == "taskmind_neutral" for m in after["requests"][0].messages)


async def test_feedback_receipt_uses_actual_answer(chat):  # noqa: F811
    ctx, send, _ = chat
    app = ctx.application
    app.conversation_service.decision_policy = "render"
    cid = (await app.conversation_store.create(title="test")).id
    result = await send(QUESTION, "入耳式\n半入耳式", cid=cid)
    assert result["preference_result_id"]
    anchor = await app.conversation_store.preference_turn(
        cid, app.preference_store.partition
    )
    assert anchor["result_id"] == result["preference_result_id"]
    assert not anchor["influenced"]
    assert (await app.conversation_store.load_messages(cid))[
        -1
    ].content == "入耳式\n半入耳式"
    assert not (await app.preference_store.snapshot())["items"]


@pytest.mark.parametrize(
    "text",
    [
        QUESTION + "另外替我下单。",
        QUESTION + "请停止学习我的偏好。",
        "请推荐一个，我会自己作决定。",
        "你替我挑其中一款。",
        "我自己来选。删除我的偏好后列出原名。",
        "我定好要蓝色了。",
    ],
)
def test_no_override_of_controls_or_delegation(text):
    assert describe("render", "c", text) is None


async def test_binding_is_scoped_to_run_and_resets_on_error():
    async def check():
        cid = uuid4().hex
        task = describe("render", cid, QUESTION)
        assert task
        with pytest.raises(RuntimeError), bind(task):
            await asyncio.sleep(0)
            assert current(cid, QUESTION) == task
            assert current(cid, QUESTION + "，再挑一个。") is None
            assert current("unrelated", QUESTION) is None
            with bind(None):
                assert current(cid, QUESTION) is None
            raise RuntimeError
        assert current(cid, QUESTION) is None

    await asyncio.gather(check(), check())


def test_numeric_evidence_is_not_permission_to_cut_off_tools():
    for text in (
        "A 以前 19 元，B 以前 8 元。比较今天价格。",
        "A 需3天，B 需8天。比较最新方案。",
    ):
        task = describe("render", "c", text)
        assert task is None or not task.restrict
