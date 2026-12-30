"""The desktop owner may inspect or remove one verified decision, never add one."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent.neutral_delivery import plan_closed
from app.memory.preferences import (
    feedback,
    lineage,
    literal_choices,
    redisplay,
    signals,
)
from app.memory.preferences.store import PreferenceConflict
from app.server.rpc import INVALID_STATE, JsonRpcError, RpcErrorCode, build_dispatcher
from tests.offline.memory.test_preference_store import context, record, sole
from tests.offline.memory.test_v5_store import ledger, reopen  # noqa: F401

OFFER = (
    "我自用的记事本，颜色有灰绿和深蓝，其他条件相同。"
    "请按这个顺序分两行列出来供我选，每行只写选项名。"
)
DISPLAY = "灰绿\n深蓝"
DELEGATE = (
    "我自己用的记事本，颜色可选深蓝或灰绿，其他条件都相同。请帮我挑一个，只回复名称。"
)


@pytest.mark.parametrize(
    "variant",
    [
        DELEGATE.replace("自己用", "朋友用"),
        DELEGATE.replace("记事本", "手提包"),
        DELEGATE.replace("颜色", "印花"),
        DELEGATE.replace("深蓝或灰绿", "深蓝或橙色"),
        DELEGATE.replace("深蓝或灰绿", "深蓝、灰绿、紫色"),
        DELEGATE.replace("或灰绿", ""),
        DELEGATE.replace("请帮我", "仅限这次，请帮我"),
        DELEGATE.replace("请帮我", "不要深蓝，请帮我"),
        DELEGATE.replace("请帮我", "深蓝已售罄，请帮我"),
        DELEGATE.replace("请帮我", "我选灰绿，请帮我"),
        DELEGATE.replace("请帮我", "只可选 20 元以内的，请帮我"),
        DELEGATE.replace("请帮我挑一个", "只列出来供我选"),
        DELEGATE + "给孩子当礼物。",
        DELEGATE + "选好替我下单。",
        DELEGATE + "用作摄影道具。",
    ],
)
def test_exact_choice_requires_the_entire_personal_open_request(variant):
    row = dict(
        scope="记事本",
        field="颜色",
        value="深蓝",
        choice_set=literal_choices.option_digest(DISPLAY.splitlines()),
    )
    match = literal_choices.strict_match
    assert match(DELEGATE, [row]) is row
    assert match(variant, [row]) is None
    assert match(DELEGATE, [row, row]) is None
    assert match(DELEGATE, [dict(row, aliases=["alias"])]) is None
    assert match(DELEGATE, [dict(row, exclusions=[["雨天"]])]) is None


@pytest.mark.parametrize("changed", ["missing", "mixed", "purpose", "condition"])
async def test_only_unanimous_verified_sets_qualify(ledger, changed):  # noqa: F811
    for i in range(4):
        evidence = dict(
            origin="independent",
            parent=f"result-{i}",
            choice=dict(spans=[[0, 2], [3, 5]], selected=2),
            choice_set=literal_choices.option_digest(DISPLAY.splitlines()),
        )
        frame = dict(audience="self", object="记事本", purpose="", conditions=[])
        if not i:
            if changed == "missing":
                del evidence["choice_set"]
            elif changed == "mixed":
                evidence["choice_set"] = literal_choices.option_digest(["橙色", "深蓝"])
            elif changed == "purpose":
                frame["purpose"] = "写生"
            else:
                frame["conditions"] = ["雨天"]
        state = await record(
            ledger,
            i,
            scope="记事本",
            field="颜色",
            value="深蓝",
            evidence=evidence,
            situation=frame,
        )
    row = sole(state)
    assert row["state"] == "active" and "choice_set" not in row
    # Deleting a conflicting source cannot promote the other three votes.
    await ledger.delete_conversation("session-0")
    row = sole(await ledger.snapshot())
    assert row["state"] == "paused" and "choice_set" not in row


@pytest.mark.parametrize(
    "source",
    [
        (OFFER, "深蓝\n灰绿"),
        (OFFER.replace("记事本", "手提包"), DISPLAY),
        (OFFER, DISPLAY),
    ],
)
async def test_bound_receipt_checks_both_messages_before_attribution(source):
    receipt = lineage.Work().finish("result", True, True)
    receipt["binding"] = redisplay.digest("chat", OFFER, DISPLAY)
    chats = SimpleNamespace(preference_lineage=AsyncMock(return_value=receipt))
    store = SimpleNamespace(partition="p", open_lineage=lambda x: x)
    work = await lineage.Work.begin(
        store, chats, "chat", "第二个", {"result_id": "result"}, source=source
    )
    if source == (OFFER, DISPLAY):
        assert work.independent and work.parent == "result"
    else:
        assert work.origin == "source_mismatch" and not work.independent


@pytest.mark.parametrize("reply", ["第二个。", "就选第二种吧。", "我选深蓝。", "深蓝"])
def test_direct_read_preserves_user_field_and_actual_position(reply):
    plan = plan_closed(OFFER, "list")
    assert plan and plan.literal == DISPLAY
    p = literal_choices.parse(OFFER, DISPLAY, reply, [])
    assert p and (p.scope, p.field, p.value, p.selected) == (
        "记事本",
        "颜色",
        "深蓝",
        2,
    )
    assert signals.grounded(p, reply, DISPLAY, influenced=False)
    assert not signals.grounded(p, reply, DISPLAY, influenced=True)


@pytest.mark.parametrize(
    "offer,visible,reply",
    [
        (OFFER, DISPLAY, "第二个或第一个"),
        (OFFER, DISPLAY, "这次先选深蓝"),
        (OFFER, DISPLAY, "第三个"),
        (OFFER, DISPLAY, "同事选深蓝"),
        (OFFER, DISPLAY, "深蓝也行"),
        (OFFER, "深蓝\n灰绿", "第二个"),
        (OFFER, "灰绿\n深蓝\n浅紫", "第二个"),
        (OFFER, "推荐灰绿\n深蓝", "第二个"),
        (OFFER.replace("我自用", "我朋友用"), DISPLAY, "第二个"),
        (OFFER.replace("颜色", "颜色和价位"), DISPLAY, "深蓝"),
        (OFFER.replace("其他条件相同", "灰绿缺货"), DISPLAY, "深蓝"),
        (OFFER.replace("我自用", "这次我自用"), DISPLAY, "第二个"),
        (OFFER.replace("其他条件相同", "默认灰绿"), DISPLAY, "第二个"),
        (OFFER + "替我下单。", DISPLAY, "第二个"),
    ],
)
def test_no_shortcut_for_ambiguous_choices(offer, visible, reply):
    assert literal_choices.parse(offer, visible, reply, []) is None


@pytest.mark.parametrize(
    "modified",
    [
        OFFER.replace("其他条件相同", "若其他条件相同"),
        OFFER.replace("供我选", "替我选"),
        OFFER.replace("分两行", "分三行"),
        OFFER.replace("灰绿和深蓝", "灰绿、深蓝、橙色"),
        OFFER.replace("每行只写选项名", "每行只写选项名和价格"),
        OFFER.replace("其他条件相同", "灰绿缺货"),
    ],
)
def test_non_transcription_stays_on_model_path(modified):
    plan = plan_closed(modified, "list")
    assert plan is None or not plan.literal


@pytest.mark.parametrize(
    "previous,current",
    [
        (OFFER, "这次先选深蓝。"),
        ("只限这次，" + OFFER, "第二项。"),
        (OFFER.replace("我自用", "我朋友用"), "深蓝"),
    ],
)
async def test_temporary_and_third_party_choices_skip_model_extraction(
    previous, current
):
    class NeverCalled:
        def get(self, _):
            pytest.fail("Excluded source must not reach the extractor")

    result = await feedback.analyze(
        NeverCalled(), None, None, current, previous, DISPLAY, []
    )
    assert result.kind == "none"


async def test_review_one_choice_and_withdraw_only_that_source(ledger):  # noqa: F811
    provenance = {
        "origin": "independent",
        "parent": "parent-secret",
        "object_id": "object-secret",
        "choice": {"spans": [[0, 2], [3, 5]], "selected": 2},
    }
    for i in range(3):
        state = await record(
            ledger, i, evidence=provenance, conversation_id="same-chat"
        )
    item = sole(state)
    assert item["state"] == "active"
    call = build_dispatcher().dispatch
    params = {"item_id": item["id"], "expected_revision": state["revision"]}
    ctx = context(ledger)
    rows = await call("preference.evidence", params, ctx)
    assert [r["position"] for r in rows["events"]] == [1, 2, 3]
    assert all(r["selected"] == r["option_count"] == 2 for r in rows["events"])
    assert all(r["supporting"] for r in rows["events"])
    raw = json.dumps(rows)
    assert not any(s in raw for s in ("-secret", "same-chat", "task-", "spans"))
    args = dict(params, action="withdraw", evidence_position=2)
    updated = sole(await call("preference.change", args, ctx))
    assert updated["support"] == 2 and updated["state"] == "observing"
    for method, payload in [("evidence", params), ("change", args)]:
        with pytest.raises(JsonRpcError) as exc:
            await call("preference." + method, payload, ctx)
        assert exc.value.code == INVALID_STATE
    store = await reopen(ledger)
    replay = await record(store, 1, evidence=provenance, input_id="transport-retry")
    assert not replay.committed and sole(replay)["support"] == 2
    await store.delete_conversation("same-chat")
    assert not (await store.snapshot())["items"]


async def test_withdrawal_cannot_activate_an_older_value(ledger):  # noqa: F811
    for i, value in enumerate(["blue", "blue", "blue", "green"]):
        state = await record(ledger, i, value=value)
    item = sole(state)
    assert item["state"] == "paused"
    updated = sole(
        await ledger.change(
            "withdraw", state["revision"], item["id"], evidence_position=1
        )
    )
    assert updated["value"] == "blue" and updated["support"] == 3
    assert updated["state"] == "paused" and not updated["strategies"]


async def test_review_access_control_and_no_fabricated_evidence(ledger):  # noqa: F811
    state = await record(ledger, 1, "declare")
    params = {"item_id": sole(state)["id"], "expected_revision": state["revision"]}
    call = build_dispatcher().dispatch
    with pytest.raises(JsonRpcError) as exc:
        await call("preference.evidence", params, context(ledger, session=None))
    assert exc.value.code == INVALID_STATE
    for invalid in [0, -1, 17, True, None]:
        with pytest.raises(JsonRpcError) as exc:
            await call(
                "preference.change",
                dict(params, action="withdraw", evidence_position=invalid),
                context(ledger),
            )
        assert exc.value.code == RpcErrorCode.INVALID_PARAMS
    with pytest.raises(PreferenceConflict):
        await ledger.change("withdraw", **params, evidence_position=1)
    assert state == await ledger.snapshot()


async def test_withdraw_after_pause_and_reopen_keeps_opt_out(ledger):  # noqa: F811
    initial = await record(ledger, 1, "correct")
    key = sole(initial)["id"]
    paused = await ledger.change("pause_auto", initial["revision"], key)
    after = await ledger.change(
        "withdraw", paused["revision"], key, evidence_position=1
    )
    assert sole(after)["auto_paused"] and sole(after)["support"] == 0
    reopened = await reopen(ledger)
    assert not (await reopened.evidence(key, after["revision"]))["events"]
    fresh = await record(reopened, 2, "correct")
    assert sole(fresh)["auto_paused"] and sole(fresh)["support"] == 1
