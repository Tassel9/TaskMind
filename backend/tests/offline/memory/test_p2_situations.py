"""P2 acceptance: no actual model access. Exercise service and real RPC boundaries."""

import json
from uuid import uuid4

import pytest

from app.memory.preferences import situations
from tests.offline.memory.test_p2_feedback import (
    MATCH,
    USE,
    host,  # noqa: F401
)
from tests.offline.memory.test_preference_turn import (
    chat,  # noqa: F401
    hints,
)

PERSONAL = dict(audience="self", object="阅读", purpose="阅读", conditions=[])
ASK = "我个人阅读时，帮我挑一种配色。"


async def seed(
    store,
    *,
    field="配色",
    scope="阅读",
    value="深色",
    kind="correct",
    conditions=(),
    count=2,
):
    for _ in range(count):
        state = await store.snapshot()
        await store.observe(
            expected_revision=state["revision"],
            conversation_id=uuid4().hex,
            task_id=uuid4().hex,
            input_id=uuid4().hex,
            scope=scope,
            field=field,
            kind=kind,
            value=value,
            situation=dict(PERSONAL, conditions=list(conditions)),
        )
    state = await store.snapshot()
    if not state["auto_apply"]:
        state = await store.change("auto_on", state["revision"])
    return state


async def test_f05_exclude_affected_context_without_an_opposite_vote(host):  # noqa: F811
    store, turn = host
    prior = await seed(store)
    # Force a bad recommendation. The correction must narrow future use even
    # if the next semantic matcher would repeat exactly the same mistake.
    bad = await turn("我在展厅阅读，帮我选配色。", "深色", USE, MATCH)
    assert hints(bad)
    feedback = await turn(
        "这里只给来宾看，不要套用我的个人偏好。",
        "知道了",
        dict(exclude=True, terms=["展厅"]),
        reply=bad,
    )
    assert feedback["work"]["origin"] == "scope_corrected"
    (row,) = (await store.snapshot())["items"]
    assert row["exclusions"] == [["展厅"]]
    assert row["state"] == "active" and row["value"] == "深色"
    assert row["support"] == prior["items"][0]["support"] == 2
    assert row["updated_at"] == prior["items"][0]["updated_at"]
    assert not hints(await turn("我在展厅阅读，请帮我挑配色。", "浅色"))
    assert hints(await turn(ASK, "深色", USE, MATCH))
    await store.delete_conversation(feedback["conversation_id"])
    (remaining,) = (await store.snapshot())["items"]
    assert "exclusions" not in remaining and remaining["state"] == "paused"
    assert not hints(await turn(ASK, "待确认"))


@pytest.mark.parametrize("terms", [["不存在"], ["深色"], ["阅读"], ["配色"], []])
async def test_scope_exclusion_cannot_name_an_unrelated_value_or_topic(
    host,  # noqa: F811
    terms,
):
    store, turn = host
    before = await seed(store)
    r = await turn("我在展厅阅读，帮我选配色。", "深色", USE, MATCH)
    await turn(
        "这里只给来宾看，不要套用我的个人偏好。",
        "好",
        dict(exclude=True, terms=terms),
        reply=r,
    )
    assert await store.snapshot() == before


async def test_scope_correction_cannot_guess_between_two_applied_fields(host):  # noqa: F811
    store, turn = host
    await seed(store)
    before = await seed(store, field="字号", value="大号")
    both = dict(MATCH, checks=[dict(n=i, relation="open") for i in [1, 2]])
    r = await turn("我在展厅阅读，帮我选配色和字号。", "深色大号", USE, both)
    assert len(r["preference_decision"]["used"]) == 2
    rejected = await turn("这里只给来宾看，不要套用我的个人偏好。", "好", reply=r)
    assert rejected["work"]["origin"] == "scope_unverified"
    assert await store.snapshot() == before


async def test_s01_opposing_limits_are_distinct_even_with_identical_labels(
    host,  # noqa: F811
):
    store, turn = host
    for period, value in [("工作日", "深色"), ("周末", "浅色")]:
        text = f"以后我在{period}阅读时用{value}。"
        p = dict(kind="declare", scope="阅读", field="配色", value=value, quote=text)
        r = await turn(text, "好的", p, PERSONAL)
        assert r["preference_decision"]["event"] == "declare"
    rows = (await store.snapshot())["items"]
    assert {i["scope"]: i["value"] for i in rows} == {
        "工作日·阅读": "深色",
        "周末·阅读": "浅色",
    }
    # Feed an over-eager match for both. Missing period cannot authorize either.
    assert not hints(await turn(ASK, "待确定", dict(use=[1, 2])))
    for period, value in [("周末", "浅色"), ("工作日", "深色")]:
        r = await turn(
            f"我在{period}阅读，帮我选配色。", value, dict(use=[1, 2]), USE, MATCH
        )
        assert value in hints(r)[0]


async def test_s01_unknown_attribute_does_not_block_an_independent_one(
    host,  # noqa: F811
):
    store, turn = host
    await seed(store, conditions=["周末"])
    await seed(store, field="字号", value="大号")
    r = await turn("我阅读时的配色已定，字号帮我挑。", "大号", USE, MATCH)
    assert "大号" in hints(r)[0] and "深色" not in hints(r)[0]


async def test_s04_observed_rooms_cannot_authorize_new_beneficiary(
    host,  # noqa: F811
):
    store, turn = host
    for room in ["客厅", "卧室"]:
        await seed(store, conditions=[room], count=1)
    for room in ["卧室", "客厅"]:
        r = await turn(f"我在{room}阅读，帮我选配色。", "深色", USE, MATCH)
        assert hints(r)
    for text in [
        "我在书房阅读，帮我选配色。",
        "我在卧室阅读，给来宾选配色。",
        "替公司选择客厅的阅读配色。",
        "我不在卧室阅读，帮我选配色。",
    ]:
        assert not hints(await turn(text, "其他"))


@pytest.mark.parametrize(
    "request_text",
    [
        "我不是周末用。我在工作日阅读，帮我挑配色。",
        "工作日或周末我阅读时要用，帮我选配色。",
        "不是周末阅读，帮我挑配色。",
    ],
)
async def test_negated_or_conflicting_time_is_not_a_match(host, request_text):  # noqa: F811
    store, turn = host
    await seed(store, conditions=["周末"])
    assert not hints(await turn(request_text, "未知"))


async def test_first_judgement_is_independent_of_historical_labels_and_choices(
    host,  # noqa: F811
):
    store, turn = host
    await seed(store)
    r = await turn(ASK, "深色", USE, MATCH)
    calls = [
        req
        for req in r["requests"]
        if req.messages[0].name == "taskmind_preference_analysis"
    ]
    assert len(calls) == 2
    assert json.loads(calls[0].messages[-1].content) == {"current": ASK}
    assert all("深色" not in msg.content for req in calls for msg in req.messages)
    assert hints(r)
    alternate = dict(USE, function="repurposed", purpose="背景装饰")
    assert not hints(
        await turn("我以阅读界面做背景装饰，帮我选配色。", "浅色", alternate)
    )


@pytest.mark.parametrize(
    "check",
    [
        dict(USE, audience="unknown"),
        dict(USE, audience="other"),
        dict(USE, function="unknown"),
        dict(USE, function="repurposed", purpose="虚构用途"),
    ],
)
async def test_uncertain_and_unsupported_usage_never_grants_permission(
    host,  # noqa: F811
    check,
):
    store, turn = host
    before = await seed(store)
    assert not hints(await turn(ASK, "待确认", check))
    assert await store.snapshot() == before


async def test_invalid_map_is_a_failure_and_not_a_successful_abstention(
    host,  # noqa: F811
):
    store, turn = host
    await seed(store)
    r = await turn(ASK, "好", USE, dict(MATCH, checks=[]))
    assert r["preference_decision"]["status"] == "error" and not hints(r)


def test_empty_context_cannot_override_a_restricted_source():
    row = dict(situations=[PERSONAL, dict(PERSONAL, conditions=["清晨"])])
    assert not situations._compatible(row, "我阅读时用什么配色")
    assert situations._compatible(row, "我清晨阅读时用什么配色")


def test_purpose_change_cannot_replace_a_previous_direction():
    row = dict(situations=[PERSONAL], value="深色")
    assert situations.clashes(row, dict(PERSONAL, purpose="投影"), "投影用浅色", "浅色")
    assert not situations.clashes(row, PERSONAL, "阅读用浅色", "浅色")


@pytest.mark.parametrize(
    ("term", "source", "expected"),
    [
        ("午休闹铃", "我午休的闹铃", "午休的闹铃"),
        ("家用", "我家自用", "家自用"),
        ("晨读", "我晨读时", "晨读"),
        ("晨读", "晨间读书或晨起读报", ""),
        ("晨读", "晨，不读", ""),
        ("晨读", "早晨不读", ""),
        ("晚餐", "我准备晚上的一份简单餐食", ""),
        ("新城", "城里新开的小店", ""),
        ("双休", "我周末休息", ""),
    ],
)
def test_condition_always_resolves_to_a_unique_literal_span(term, source, expected):
    assert situations._source_span(term, source) == expected
    assert not expected or expected in source
