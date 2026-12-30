"""The new paths run through actual dispatch, receipts and the mock adapter."""

from dataclasses import asdict
from uuid import uuid4

import pytest

from app.agent.decision_context import describe
from app.decision import assess
from app.memory.preferences import delivery, execution, intent, mandate
from app.memory.preferences.diagnostics import capture
from app.server.rpc.methods.conversations import conversation_send
from tests.offline.memory.test_preference_turn import chat, hints  # noqa:F401

CLOSED = "页面样式可选窄栏或宽栏。你来决定。算了，我自己选。逐行列出原名。"


def test_beneficiary_alone_does_not_grant_or_revoke_choice():
    text = "我有两个选择，一个是松木，另一个是硬枫。这是给我自己选的。"
    assert not assess(text).delegated
    request = text + "请你替我挑一个，只写原名。"
    assert assess(request).personal
    row = dict(
        id="x", revision=2, source="inferred", scope="家具", field="面材", value="松木"
    )
    spec, result = execution.prepare(request, row, ordinary=True, authorized=True)
    assert result == "eligible" and spec.choices == ("松木", "硬枫")
    assert not execution.prepare(request, row, ordinary=True)[0]
    for veto in ("最后我自己选。", "不过不选松木。", "改为我自己挑。", "松木缺货。"):
        assert not execution.prepare(
            request + veto, row, ordinary=True, authorized=True
        )[0]
    for bad in (
        text.replace("两个", "三个"),
        text + "还有一个是灰木。",
        text + "款式有甲和乙。",
        text.replace("硬枫", "松木"),
        text.replace("一个是松木", "一个是松木或水曲柳"),
    ):
        assert not execution.prepare(
            bad + "请替我挑一个，只写原名。", row, ordinary=True, authorized=True
        )[0]


@pytest.mark.parametrize("policy", ["d3", "semantic"])
async def test_local_transcript_uses_real_receipt_but_never_requires_model(
    chat,  # noqa: F811
    policy,
):
    ctx, _, adapter = chat
    app = ctx.application
    app.preference_store.v5 = app.preferences.p2 = app.preferences.p3 = True
    app.conversation_service.decision_policy = policy
    before = await app.preference_store.snapshot()
    cid = (await app.conversation_store.create(title="isolated")).id
    request = dict(input_id=uuid4().hex, content=CLOSED, conversation_id=cid)
    with capture() as log:
        response = await conversation_send(request, ctx)
    assert not adapter.requests and not response["result"].tool_calls
    assert response["result"].learnable and response["result"].steps == 0
    assert response["content"] == "窄栏\n宽栏"
    assert any(d["stage"] == "neutral_delivery" and d["reason"] == "local" for d in log)
    saved = await app.conversation_store.load_messages(cid)
    assert [m.content for m in saved] == [CLOSED, "窄栏\n宽栏"]
    entry = await app.conversation_store.preference_turn(
        cid, app.preference_store.partition
    )
    assert entry and entry["result_id"] == response["preference_result_id"]
    assert not entry["influenced"] and before == await app.preference_store.snapshot()


@pytest.mark.parametrize(
    "text",
    [
        "我自己选。材料有硬木和软木，按我的习惯给个建议，最后我决定。",
        "可选青瓷和白瓷，只列选项，我自己决定。",
        "按我的习惯给个建议：玻璃或陶瓷，最后我再定。",
    ],
)
async def test_preference_reference_is_not_a_declaration(chat, text):  # noqa:F811
    ctx, send, _ = chat
    app = ctx.application
    app.preference_store.v5 = app.preferences.p2 = app.preferences.p3 = True
    app.conversation_service.decision_policy = "d3"
    prev = await app.preference_store.snapshot()
    answer = await send(text, "仅供参考")
    assert not hints(answer)
    assert not answer["preference_decision"]["event"]
    assert len(answer["requests"]) == 1
    assert prev == await app.preference_store.snapshot()


def test_control_and_declared_intent_survive():
    for text in (
        "以后偏好改成横排，请记住，然后列出两项。",
        "停止学习排版偏好。列出两项。",
    ):
        d = assess(text)
        assert not mandate.bind(d, text).reading_only
        assert not describe("d3", "c", text)
    text = "以后我自己用的纸面都选粗面，请记住。"
    assert mandate.bind(assess(text), text).accepts_declaration(text, "粗面")


def test_format_recognition_requires_separate_permission():
    row = dict(
        id="r", revision=4, source="inferred", scope="封面", field="图案", value="圆点"
    )
    for form in ("只给名称", "只给出名称", "只留原名", "仅回复选项名称"):
        text = "我自己用的封面，图案有条纹和圆点。请替我挑一个，" + form + "。"
        d = assess(text)
        assert d.personal
        if form == "只给名称":
            assert delivery.contract(text, row) is None
        spec, reason = execution.prepare(text, row, ordinary=True, authorized=True)
        assert reason == "eligible" and spec.choices[spec.target] == "圆点"
    assert not delivery.single_name("只给名称，同时解释理由")
    assert not assess("我自己选。列出这两个，只给名称。").personal


def test_additional_evidence_cannot_override_a_hard_veto():
    proposal = intent.Proposal(
        task="delegate",
        audience="self",
        quote="帮我选一个",
        options=["甲", "乙"],
        copy=False,
    )
    for text in (
        "候选为甲和乙。帮我选一个。等等，我自己选。",
        "甲和乙。帮我选一个，但甲已经售罄。",
        "甲和乙。帮我选一个，只作参考。",
        "我朋友说‘帮我选一个’，选项是甲和乙。",
        "选项为甲和乙，帮我选一个并直接转账。",
    ):
        base = assess(text)
        assert not intent.resolve(text, base, proposal).decision.personal
    t = "我先考虑甲和乙。"
    assert intent.resolve(t, assess(t), proposal).decision == assess(t)
    assert "甲" not in str(asdict(assess(t)))


def test_candidate_evidence_cannot_reorder_or_insert_items():
    text = "可选青柠和樱桃。"
    assert intent.originals(text, ["青柠", "樱桃"]) == ("青柠", "樱桃")
    for bad in (["樱桃", "青柠"], ["青柠", "甜樱桃"], ["青柠", "青柠"]):
        assert not intent.originals(text, bad)


async def test_invalid_semantic_result_is_local_abstention(chat):  # noqa:F811
    ctx, send, _ = chat
    ctx.application.conversation_service.decision_policy = "semantic"
    text = "可选和风、极简。帮我选一个。"
    with capture() as log:
        result = await send(text, "和风", analysis={"invalid": True})
    assert any(d["stage"] == "intent" and d["reason"] == "invalid" for d in log)
    assert not hints(result)
    assert not result["preference_decision"]["event"]
