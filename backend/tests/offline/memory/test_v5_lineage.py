"""V5 service tests through authenticated conversation RPC, no network."""

import json
import sqlite3

import pytest

from app.memory.preferences.lineage import continue_work
from tests.offline.memory.test_preference_turn import (
    _populate,
    chat,  # noqa: F401
    hints,
    proposal,
)


@pytest.fixture
async def work_chat(chat):  # noqa: F811
    ctx, send, adapter = chat
    store = ctx.application.preference_store
    store.v5 = True

    async def lookup(row):
        blob = await ctx.application.conversation_store.preference_lineage(
            store.partition, row["result"].run_id
        )
        return store.open_lineage(blob) if blob else None

    return ctx, send, store, lookup


async def follow(send, row, text, analysis, answer="已修改"):
    return await send(
        text,
        answer,
        cid=row["conversation_id"],
        previous=row["preference_result_id"],
        analysis=analysis,
    )


async def test_identical_prompts_have_independent_decisions(work_chat):
    _, send, store, lookup = work_chat
    tasks = set()
    for i in range(3):
        first = await send("画画用什么纸面？都列出来。", "光面\n粗面")
        selected = await follow(
            send,
            first,
            "第二个",
            proposal(
                "choose",
                "第二个",
                "粗面",
                options=["光面", "粗面"],
                selected=2,
                target=int(i > 0),
            ),
        )
        initial = await lookup(first)
        evidence = await lookup(selected)
        assert initial["task"] == evidence["task"]
        assert evidence["parent"] == initial["result"]
        tasks.add(evidence["task"])
        item = (await store.snapshot())["items"][0]
        assert (item["support"], item["state"]) == (
            i + 1,
            "active" if i == 2 else "observing",
        )
    assert len(tasks) == 3
    with sqlite3.connect(store.database) as db:
        owner, encrypted = db.execute(
            "SELECT owner, encrypted FROM preference_state"
        ).fetchone()
    doc = json.loads(store._cipher.unprotect(encrypted, owner))
    events = doc["items"][item["id"]]["events"]
    assert len({e["evidence"]["parent"] for e in events}) == 3
    for e in events:
        assert e["evidence"]["choice"] == dict(spans=[[0, 2], [3, 5]], selected=2)
    assert "spans" not in json.dumps(await store.snapshot())


async def test_work_version_cannot_authorize_an_old_ordinal(work_chat):
    ctx, send, store, lookup = work_chat
    first = await send("起草一份邀请函", "初稿")
    feedback = dict(
        kind="correct", scope="邀请函", field="语气", value="正式", quote="改为正式"
    )
    a = await follow(send, first, "改为正式", feedback)
    b = await follow(send, a, "把这段放到最后", {"kind": "none"})
    other = (await ctx.application.conversation_store.create(title="v2")).id
    with continue_work(other, b["preference_result_id"]):
        c = await send("继续修改原稿", "修改版", cid=other)
    d = await follow(send, c, "改为正式", {**feedback, "target": 1})
    assert len({(await lookup(row))["task"] for row in (a, b, c, d)}) == 1
    assert (await lookup(d))["origin"] == "repeated_instruction"
    assert (await store.snapshot())["items"][0]["support"] == 1
    stale = await send("选第二个", "好", cid=other, previous=a["preference_result_id"])
    assert stale["preference_result_id"] is None
    assert await lookup(stale) is None
    await ctx.application.conversation_store.delete(a["conversation_id"])
    assert await lookup(a) is None


async def test_influence_is_not_a_new_hint(work_chat):
    ctx, send, store, lookup = work_chat
    await _populate(ctx, n=2, kind="correct")
    row = await send(
        "帮我挑画画的纸面", "光面", analysis={"mode": "recommend", "use": [1]}
    )
    first = await lookup(row)
    assert first["refs"] and first["attempts"][-1]["refs"] == first["refs"]
    assert hints(row)
    for text in ["改用粗面", "还是用粗面"]:
        row = await follow(
            send, row, text, proposal("correct", text, "粗面", target=1), "光面"
        )
        data = await lookup(row)
        assert not hints(row)
        assert data["origin"] == "execution_reminder"
        assert data["refs"] == first["refs"]
        assert data["attempts"] == [{"attempt": 1, "refs": {}}]
        assert data["generated"] and data["saved"] and data["displayed"] is None
        assert "粗面" not in json.dumps(data, ensure_ascii=False)
        assert (await store.snapshot())["items"][0]["support"] == 2


async def test_unverified_continuation_and_user_revision_are_observations(work_chat):
    _, send, store, lookup = work_chat
    for text, reason in [
        ("继续改上次的版本", "uncertain_independence"),
        ("请把记录按原样写，按厘米记录。", "requested_revision"),
    ]:
        row = await send(text, "10厘米")
        after = await follow(
            send,
            row,
            "改用米",
            dict(
                kind="correct",
                scope="长度记录",
                field="计量单位",
                value="米",
                quote="改用米",
            ),
        )
        assert (await lookup(after))["origin"] == reason
        assert not (await store.snapshot())["items"]


async def test_new_work_within_same_conversation(work_chat):
    _, send, store, lookup = work_chat
    first = await send("帮我写一段个人自述", "版本甲")
    p = dict(
        kind="correct",
        scope="个人自述",
        field="语气",
        value="幽默",
        quote="改用幽默的语气",
    )
    a = await follow(send, first, p["quote"], p)
    b = await follow(send, a, "另外写一份个人自述", None, "版本乙")
    c = await follow(send, b, "改用幽默的语气", {**p, "target": 1})
    assert (await lookup(a))["task"] != (await lookup(c))["task"]
    assert (await store.snapshot())["items"][0]["support"] == 2


@pytest.mark.parametrize(
    "edit", ["请整理一下段落顺序", "请写得更自然一点", "把结尾移动到开头"]
)
@pytest.mark.parametrize("specified", [False, True])
async def test_edit_verbs_cannot_reset_decisions_or_the_users_request(
    work_chat, edit, specified
):
    _, send, store, lookup = work_chat
    p = dict(kind="correct", scope="摘要", field="句式", value="短句")
    a = await send("请用短句写一份摘要" if specified else "请写一份摘要", "初稿")
    if not specified:
        a = await follow(send, a, "请改用短句", {**p, "quote": "请改用短句"})
    b = await follow(send, a, edit, {"kind": "none"}, "编辑过的稿件")
    c = await follow(
        send,
        b,
        "还是用短句",
        {**p, "quote": "还是用短句", "target": int(not specified)},
    )
    assert (await lookup(a))["task"] == (await lookup(c))["task"]
    data = await lookup(c)
    rows = (await store.snapshot())["items"]
    if specified:
        assert data["origin"] == "instruction_repeated" and not rows
    else:
        assert data["origin"] == "repeated_instruction" and rows[0]["support"] == 1


async def test_revoke_during_budget_reservation_does_not_send_hint(
    work_chat, monkeypatch
):
    from app.agent.budget_scope import BudgetScope

    ctx, send, store, lookup = work_chat
    before = await _populate(ctx, n=2, kind="correct")
    reserve = BudgetScope.reserve

    async def withdraw(scope, kind):
        slot = await reserve(scope, kind)
        if kind == "main":
            await store.change("forget", before["revision"], before["items"][0]["id"])
        return slot

    monkeypatch.setattr(BudgetScope, "reserve", withdraw)
    row = await send(
        "帮我挑画画的纸面", "光面", analysis={"mode": "recommend", "use": [1]}
    )
    assert not hints(row) and not (await store.snapshot())["items"]
    assert row["preference_decision"]["status"] == "stale"
    assert not (await lookup(row))["refs"]


@pytest.mark.parametrize("specified", [False, True])
async def test_explicit_correction_of_another_uninfluenced_attribute(
    work_chat, specified
):
    from tests.offline.agent.test_agent_runtime import model_response

    ctx, send, store, lookup = work_chat
    await _populate(ctx, n=2, kind="correct")
    first = await send(
        "帮我挑画画的纸面，" + ("颜色请用蓝色。" if specified else "颜色也帮我选。"),
        "粗面，颜色红色",
        analysis={"mode": "recommend", "use": [1]},
    )
    # The alias query rejects the previously used, unrelated attribute.
    text = "颜色改成蓝色"
    pick = dict(
        kind="correct", scope="个人绘画", field="颜色", value="蓝色", quote=text
    )
    adapter = ctx.application.preferences.registry.get("fake")
    adapter.responses.append(model_response(content=json.dumps(pick)))
    row = await follow(send, first, text, {"use": []}, "粗面，颜色蓝色")
    assert hints(first) and not hints(row)
    items = (await store.snapshot())["items"]
    assert len(items) == (1 if specified else 2)
    assert (await lookup(row))["origin"] == (
        "instruction_repeated" if specified else "correction"
    )


@pytest.mark.parametrize("first", ["请改用短句", "改成短句"])
@pytest.mark.parametrize("target", [0, 1])
async def test_switching_subsequent_edits_replaces_only_one_vote(
    work_chat, first, target
):
    from tests.offline.agent.test_agent_runtime import model_response

    ctx, send, store, lookup = work_chat
    adapter = ctx.application.preferences.registry.get("fake")
    row = await send("写一份摘要", "初稿")
    for i, text in enumerate((first, "改成长句", "改成短句")):
        value = text[-2:]
        p = dict(
            kind="correct",
            scope="摘要",
            field="句式",
            value=value,
            quote=text,
            target=target if i else 0,
        )
        if i:
            adapter.responses.append(model_response(content=json.dumps(p)))
            p = {"use": []}  # The new direction is not the same value.
        row = await follow(send, row, text, p, value)
        assert (await lookup(row))["origin"] == "correction"
        (item,) = (await store.snapshot())["items"]
        assert (item["support"], item["value"], item["state"]) == (
            1,
            value,
            "observing",
        )


async def test_unbound_and_temporary_feedback_stay_out_of_general_memory(
    work_chat, monkeypatch
):
    from app.agent.memory_post_run import PostRunMemoryCoordinator

    scheduled = []

    async def trace(self, *args, **kwargs):
        scheduled.append(kwargs["user_input"])

    monkeypatch.setattr(PostRunMemoryCoordinator, "schedule", trace)
    _, send, store, _ = work_chat
    first = await send("写一段摘要", "初稿")
    await send("请改用短句", "好", cid=first["conversation_id"], previous="expired")
    await send("请改用短句", "好")
    await send("这次请改用短句", "好")
    await send("选第二个", "好")
    await send("请把公里换算为米", "可以")
    assert scheduled == ["写一段摘要", "请把公里换算为米"]
    assert not (await store.snapshot())["items"]


@pytest.mark.parametrize(
    ("message", "value", "retained"),
    [
        ("把这两行换个顺序，其他不动。", "其他不动", False),
        ("把边框改为圆角，其余部分保持原样。", "其余部分保持原样", False),
        ("把边框改为圆角，其余部分保持原样。", "圆角", True),
        ("改用竖排，剩下的设置不要修改。", "剩下的设置不要修改", False),
        ("封面改用蓝色，其它保持不变。", "蓝色", True),
    ],
)
async def test_preserving_other_attributes_is_not_a_direction(
    work_chat, message, value, retained
):
    _, send, store, lookup = work_chat
    first = await send("给我设计一张邀请卡", "初稿")
    feedback = dict(
        kind="correct", scope="邀请卡", field="样式", value=value, quote=message
    )
    result = await follow(send, first, message, feedback)
    assert (await lookup(result))["origin"] == (
        "correction" if retained else "no_new_direction"
    )
    assert [i["value"] for i in (await store.snapshot())["items"]] == (
        [value] if retained else []
    )
