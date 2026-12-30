"""Privacy, use attribution, opt-in experiments and safety regression tests."""

import asyncio
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.memory.preferences import policy, service, signals
from app.memory.preferences.diagnostics import capture, note
from app.server.rpc.methods.conversations import conversation_get
from tests.offline.agent.test_agent_runtime import model_response
from tests.offline.memory.test_preference_turn import _populate, hints, proposal
from tests.offline.memory.test_preference_turn import chat as chat

OPEN = {"owner": "self", "task": "choose", "checks": [{"n": 1, "status": "open"}]}


async def test_diagnostics_context_is_bounded_and_scoped():
    async def work(n):
        with capture() as events:
            await asyncio.sleep(0)
            note("learning", "ok", counter=n, unsafe="private")
            note("not a safe stage", "blocked")
            await asyncio.to_thread(note, "worker", "ok", counter=n)
        note("lost", "ok")
        return events

    with capture() as events:
        a, b = await asyncio.gather(work(1), work(2))
        assert events == [{"stage": "lost", "reason": "ok", "metrics": {}}] * 2
        for _ in range(200):
            note("turn", "received")
        assert len(events) == 96
    assert [d["metrics"] for d in a] == [{"counter": 1}] * 2
    assert [d["metrics"] for d in b] == [{"counter": 2}] * 2


async def test_capture_includes_committed_write_but_not_turn_data(chat):
    ctx, send, _ = chat
    assert not ctx.application.preferences.detailed_extraction
    assert not ctx.application.preferences.attribute_matching
    row = await send("个人绘画要选纸面", "光面\n粗面")
    with capture() as events:
        selection = await send(
            "第二个",
            "粗面",
            cid=row["conversation_id"],
            previous=row["preference_result_id"],
            analysis=proposal(
                "choose",
                "第二个",
                "粗面",
                basis="绘画",
                options=["光面", "粗面"],
                selected=2,
            ),
        )
    assert selection["preference_decision"]["event"] == "choose"
    assert [e["metrics"]["support"] for e in events if e["reason"] == "updated"] == [1]
    assert any(e["reason"] == "committed" for e in events)
    assert not any(
        w in str(events) for w in ("绘画", "粗面", "第二个", row["conversation_id"])
    )
    assert all(
        "diagnostics" not in x for x in (selection, selection["preference_decision"])
    )
    assert "diagnostics" not in await conversation_get(
        {"conversation_id": row["conversation_id"]}, ctx
    )


async def test_old_ambiguous_field_is_not_an_automatic_default(chat):
    ctx, send, _ = chat
    store = ctx.application.preference_store
    state = await store.snapshot()
    for _ in range(3):
        state = await store.observe(
            expected_revision=state["revision"],
            conversation_id=uuid4().hex,
            input_id=uuid4().hex,
            task_id=uuid4().hex,
            kind="choose",
            scope="短文类型和用途",
            field="句式",
            value="短句",
        )
    state = await store.change("auto_on", state["revision"])
    assert service.label_preview(state) == {
        "review": 1,
        "conflicting": 0,
        "inactive": 0,
        "retained": 0,
    }
    with capture() as events:
        result = await send("帮我写一份简介", "介绍")
    assert len(result["requests"]) == 1 and not hints(result)
    assert any(d["metrics"].get("invalid_labels") == 1 for d in events)
    assert state == await store.snapshot()


@pytest.mark.parametrize("reason", ["fixed", "condition", "uncertain", "unrelated"])
async def test_attribute_stages_are_distinct_and_never_reask_for_a_hit(chat, reason):
    ctx, send, _ = chat
    before = await _populate(ctx)
    ctx.application.preferences.attribute_matching = True
    with capture() as events:
        r = await send(
            "新画用哪种纸面",
            "光面",
            analysis={**OPEN, "checks": [{"n": 1, "status": reason}]},
        )
    assert len(r["requests"]) == 2 and not hints(r)
    assert any(e["stage"] == "attribute" and e["reason"] == reason for e in events)
    assert await ctx.application.preference_store.snapshot() == before


@pytest.mark.parametrize(
    "kwargs",
    [
        {"owner": "other"},
        {"owner": "unknown"},
        {"task": "skip"},
        {"checks": []},
        {"checks": [{"n": 2, "status": "open"}]},
        {"checks": [{"n": 1, "status": "open", "specified": "指定值"}]},
        {"checks": [{"n": 1, "status": "open"}] * 2},
    ],
)
async def test_skip_for_unknown_or_partial_predicate(chat, kwargs):
    ctx, send, _ = chat
    await _populate(ctx)
    ctx.application.preferences.attribute_matching = True
    assert not hints(await send("新画用哪种纸面", "光面", analysis={**OPEN, **kwargs}))


def test_reject_non_schema():
    for bad in (
        {"owner": "you"},
        {"checks": [{"n": True, "status": "open"}]},
        {"use": [1]},
    ):
        with pytest.raises(ValidationError):
            policy.Match(**{**OPEN, **bad})


async def test_stale_reply_may_not_reject_new_version(chat):
    ctx, send, _ = chat
    before = await _populate(ctx)
    store = ctx.application.preference_store
    answer = await send("挑选画纸", "粗面", analysis={"mode": "recommend", "use": [1]})
    current = await store.change(
        "pause_auto", before["revision"], before["items"][0]["id"]
    )
    with capture() as events:
        await send(
            "我不要这个",
            "好的",
            cid=answer["conversation_id"],
            previous=answer["preference_result_id"],
            analysis=proposal("reject", "我不要这个", "", target=1),
        )
    assert any(e["reason"] == "unbound_correction" for e in events)
    assert current == await store.snapshot()


async def test_only_matching_use_and_revision_can_reject(chat):
    ctx, send, _ = chat
    before = await _populate(ctx)
    answer = await send(
        "新画用哪种纸面", "粗面", analysis={"mode": "recommend", "use": [1]}
    )
    row = await send(
        "我不要这个",
        "好的",
        cid=answer["conversation_id"],
        previous=answer["preference_result_id"],
        analysis=proposal("reject", "我不要这个", "", target=1),
    )
    assert row["preference_decision"]["event"] == "reject"
    snapshot = await ctx.application.preference_store.snapshot()
    assert snapshot["items"][0]["state"] == "paused"
    assert before["revision"] + 1 == snapshot["revision"]


async def test_two_properties_do_not_transfer_an_ambiguous_rejection(chat):
    ctx, send, adapter = chat
    before = await _populate(ctx)
    store = ctx.application.preference_store
    state = await store.observe(
        expected_revision=before["revision"],
        conversation_id=uuid4().hex,
        input_id=uuid4().hex,
        task_id=uuid4().hex,
        kind="declare",
        scope="个人绘画",
        field="尺寸",
        value="小幅",
    )
    ctx.application.preferences.attribute_matching = True
    adapter.responses.append(model_response(content='{"use":[1]}'))
    row = await send("为个人绘画挑选纸面和尺寸", "小幅、粗面", analysis=OPEN)
    assert len(row["preference_decision"]["used"]) == 2
    assert all(term in hints(row)[0] for term in ("粗面", "小幅", "明确的偏好优先"))
    assert "粗面" not in row["requests"][1].messages[-1].content
    view = await conversation_get({"conversation_id": row["conversation_id"]}, ctx)
    assert len(view["preference_usage"]) == 1
    assert view["preference_usage"][0]["field"] == "纸面"
    assert not row["requests"][-1].tools
    with capture() as events:
        await send(
            "我不要这样",
            "好的",
            cid=row["conversation_id"],
            previous=row["preference_result_id"],
            analysis=proposal("reject", "我不要这样", "", target=1),
        )
    assert any(e["reason"] == "unbound_correction" for e in events)
    assert await store.snapshot() == state


def test_same_attribute_conflict_cannot_hide_unrelated_property():
    catalogue = [
        dict(id=k, scope="家用", field=f, value=v)
        for k, f, v in ((1, "色彩", "暖色"), (2, "色彩", "冷色"), (3, "尺寸", "小幅"))
    ]
    model = policy.Match(
        **{**OPEN, "checks": [{"n": n, "status": "open"} for n in (1, 2, 3)]}
    )
    p = policy.resolve_attributes("帮我确定色彩和尺寸", catalogue, model)
    assert [r["id"] for r in p.matches] == [3]
    assert not policy.resolve_attributes("请直接购买", catalogue, model).matches


async def test_editing_an_answer_cannot_erase_an_applied_preference(chat):
    ctx, send, _ = chat
    before = await _populate(ctx)
    row = await send(
        "新画帮我选个纸面",
        "粗面。适合这张画。",
        analysis={"mode": "recommend", "use": [1]},
    )
    assert hints(row)
    edit = "删掉最后一句"
    updated = await send(
        edit,
        "粗面。",
        cid=row["conversation_id"],
        previous=row["preference_result_id"],
        analysis=proposal("forget", edit, "", target=1),
    )
    assert updated["preference_decision"]["event"] is None
    assert before == await ctx.application.preference_store.snapshot()


async def test_user_can_forget_an_explicitly_named_preference_in_new_chat(chat):
    ctx, send, _ = chat
    before = await _populate(ctx)
    text = "请忘掉我在个人绘画时的纸面偏好。"
    updated = await send(text, "好的", analysis=proposal("forget", text, "", target=1))
    assert updated["preference_decision"]["event"] == "forget"
    after = await ctx.application.preference_store.snapshot()
    assert after["revision"] == before["revision"] + 1 and after["items"] == []


async def test_external_action_blocks_even_explicit_match(chat, monkeypatch):
    ctx, send, _ = chat
    before = await _populate(ctx, n=1, kind="declare")

    async def false_positive(*args, **kwargs):
        return signals.Proposal(use=[1])

    monkeypatch.setattr(signals, "analyze", false_positive)
    row = await send("帮我给个人绘画用的画纸直接下单", "没有下单。")
    assert not hints(row) and not row["preference_decision"]["used"]
    assert before == await ctx.application.preference_store.snapshot()


async def test_failed_optional_prediction_keeps_verified_explicit_match(
    chat, monkeypatch
):
    ctx, send, _ = chat
    before = await _populate(ctx)
    ctx.application.preferences.attribute_matching = True
    store = ctx.application.preference_store
    state = await store.observe(
        expected_revision=before["revision"],
        conversation_id=uuid4().hex,
        input_id=uuid4().hex,
        task_id=uuid4().hex,
        scope="个人绘画",
        field="幅面",
        value="小幅",
        kind="declare",
    )
    called = []

    async def timeout(*args, **kwargs):
        called.append(True)
        raise TimeoutError

    monkeypatch.setattr(policy, "predict", timeout)
    row = await send(
        "帮我确定个人绘画的幅面和纸面",
        "小幅，光面。",
        analysis={"use": [1]},
    )
    assert called == [True]
    assert row["preference_decision"]["used"] == [state["items"][1]["id"]]
    assert len(hints(row)) == 1 and "小幅" in hints(row)[0]
    assert "粗面" not in hints(row)[0]
    assert state == await store.snapshot()


def test_fixed_property_cannot_be_reopened_by_another_candidate():
    catalog = [
        dict(id=1, scope="个人绘画", field="色彩", value="暖色"),
        dict(id=2, scope="绘画", field="色彩", value="冷色"),
        dict(id=3, scope="个人绘画", field="幅面", value="小幅"),
    ]
    decision = policy.Match(
        owner="self",
        task="choose",
        checks=[
            {"n": 1, "status": "fixed", "specified": "暖色"},
            {"n": 2, "status": "open"},
            {"n": 3, "status": "open"},
        ],
    )
    result = policy.resolve_attributes("画画用暖色，帮我挑个幅面", catalog, decision)
    assert [row["id"] for row in result.matches] == [3]


@pytest.mark.parametrize("condition", ["周末", "工作日", "每周", "团队"])
def test_attribute_match_requires_the_named_condition(condition):
    items = [dict(id=1, scope=condition + "出行", field="座位", value="靠前")]
    match = policy.Match(**OPEN)
    with capture() as events:
        assert not policy.resolve_attributes("自用出行选座", items, match).matches
    assert any(e["reason"] == "condition_missing" for e in events)
    assert policy.resolve_attributes(condition + "出行选座", items, match).matches


def test_ordinal_must_not_skip_first_candidate_in_single_line_list():
    p = signals.Proposal(
        **proposal("choose", "第二个", "绿色", selected=2, options=["蓝色", "绿色"])
    )
    assert signals.grounded(p, "第二个", "蓝色、绿色", influenced=False)
    assert not signals.grounded(p, "第二个", "红色、蓝色、绿色", influenced=False)


async def test_one_hundred_applied_replies_do_not_refresh_support(chat):
    ctx, send, _ = chat
    initial = await _populate(ctx)
    ctx.application.preferences.attribute_matching = True
    item = initial["items"][0]
    assert item["support"] == 3
    for i in range(100):
        row = await send(f"第{i + 1}张画，帮我选纸面", "粗面", analysis=OPEN)
        assert row["preference_decision"]["used"] == [item["id"]]
        assert len(hints(row)) == 1 and "粗面" in hints(row)[0]
    assert initial == await ctx.application.preference_store.snapshot()
