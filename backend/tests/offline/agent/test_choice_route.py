"""D4 source permissions and safety across RPC, matching and delivery."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent import feasibility
from app.agent.choice_route import route
from app.agent.decision_context import describe
from app.agent.neutral_delivery import plain_name, terminal_answer
from app.decision import assess
from app.memory.preferences import mandate, signals
from tests.offline.memory.test_preference_turn import chat, hints  # noqa:F401


@pytest.mark.parametrize(
    "text",
    [
        "别用我的偏好，给我选甲或乙，只回名称。",
        "我自己用，甲和乙。不要用我的记忆，请你替我定一个，只答名称。",
        "我个人使用，甲和乙，请你决定。上回的选择都别参考了。",
        "我自己用，可选甲和乙。今天你帮我挑一个，别读取历史记忆。",
        "我自用的封面有蓝色和绿色。请不要使用过去的对话，给我挑一个，只回名称。",
        "替同事选择甲乙之一，告诉我为什么。",
        "甲乙两项，你来选。等一下，别替我决定了，先介绍优缺点。",
        "我自己用，路线可选甲线或乙线。这次你来选一个。今天16点前到就行，只回名称。",
        "我的鞋有黑色和白色。现在换他穿。你定一种，只答选项名。",
        "我今晚自己吃，可选甲和乙。这次我选甲，只回名称。",
    ],
)
def test_denies_both_channels_independently(text):
    routing = route(text, assess(text))
    assert routing.withhold and not routing.query
    task = describe("d4", "cid", text)
    assert task and task.guard_memory and task.guard_only().guard_memory
    assert not describe("off", "cid", text)


@pytest.mark.parametrize(
    "text",
    [
        "我上次选了什么，查一下旧记录，回原名。",
        "甲和乙的价格需要联网查询，优先考虑便宜的，只答名称。",
        "对比附件中的两份文件，只写两行原名。",
        "请查我的日历，哪个时段有空，只答一个原名。",
        "先查上个月的偏好，再比较下列两种候选。",
    ],
)
def test_preserves_external_sources(text):
    task = describe("d4", "cid", text)
    assert not task or not task.restrict
    if "上次" in text or "偏好" in text:
        assert not task or not task.guard_memory


def test_time_context_isolated_from_writes():
    query = "这次，我自己用，松木和胡桃木都可以，你帮我决定，回一个原名。"
    planned = route(query, assess(query))
    assert planned.query and planned.read_only and not planned.withhold
    assert not signals.exception(planned.query)
    assert mandate.bind(planned.decision, query).may_apply
    for text in (
        "这次我自己带孩子，路线有甲和乙。请你决定。",
        "今晚给他用，这次你选。",
    ):
        assert not route(text, assess(text)).query


def test_option_normalization_never_guesses_or_reverses_a_value():
    names = ("雾蓝", "杏色")
    for answer in ("**雾蓝**", "选雾蓝。", "答案为雾蓝", "「雾蓝」"):
        assert plain_name(answer, names) == "雾蓝"
    for answer in ("不要选雾蓝", "杏色、雾蓝", "选灰蓝", "雾蓝不适合你", "换成杏色吧"):
        assert plain_name(answer, names) is None


def test_evidence_must_be_grounded_and_sole_feasible_candidate():
    query = "可选石板或松木。石板宽2米，松木宽4米。"
    checks = [
        dict(name=name, fact=fact, result="x", feasible=ok)
        for name, fact, ok in [
            ("石板", "石板宽2米", False),
            ("松木", "松木宽4米", True),
        ]
    ]

    def dump():
        return json.dumps(dict(checks=checks), ensure_ascii=False)

    assert feasibility.candidate(query, dump()) == "松木"
    checks[1]["result"] = "4米满足宽度要求。" * 8
    assert feasibility.candidate(query, dump()) == "松木"
    for change in (
        dict(name="红木"),
        dict(fact="不存在"),
        dict(feasible=False),
        dict(feasible=None),
    ):
        checks[1] = dict(name="松木", fact="松木宽4米", result="x", feasible=True)
        checks[1].update(change)
        assert not feasibility.candidate(query, dump())


def test_quantity_restriction_is_not_itself_a_choice():
    query = "只允许选一项，甲每份2元，乙每份3元，需3份，预算6元，名称写一个就好。"
    assert route(query, assess(query)).check_required
    for text in (
        "我决定用甲。" + query,
        "临时改用乙。" + query,
        "我自己用，甲和乙，只能选一个，给我选一个，只报原名。",
    ):
        assert not route(text, assess(text)).check_required


def test_conditional_result_has_priority_over_one_line_or_name_only():
    query = (
        "可选红线与蓝线。红线长75米，蓝线长63米。要求少于80米。请用一行作答。"
        "若只有一条符合照抄原名，多条答“待定”，没有则答“放弃”。"
    )
    result = route(query, assess(query))
    assert result.reason == "conditional" and result.withhold and result.guard_memory
    assert result.read_only and result.plan and "分支" in result.plan.instruction
    delivery = describe("d4", "abc", query)
    assert not delivery.direct and not delivery.single_names
    assert delivery.clean("核对完成。\n\n**待定**") == "待定"
    for prefix in (
        "请先查询上次的记录。",
        "必须先联网核实。",
        "撤回委托。",
        "请说明理由。",
    ):
        other = prefix + query
        assert route(other, assess(other)).reason != "conditional"


@pytest.mark.parametrize(
    "text",
    [
        "不可：\n\n采用",
        "采用\n\n保留",
        "采用或保留",
        "结果：\n不采用",
        "核对完成。\n\n未知",
        "这次先不选\n\n采用",
        "题目\n采用",
    ],
)
def test_terminal_rejects_conflicting_or_unlisted_answers(text):
    assert terminal_answer(text, ("采用", "保留")) is None


async def test_no_extra_review_for_fully_proved_or_open_task(monkeypatch):
    ask = AsyncMock()
    monkeypatch.setattr(signals, "classify_json", ask)
    for text in (
        "可选甲和乙。排除乙，告诉我剩余的原名。",
        "先上网查询甲和乙的价格，预算不超过10元，选一个只写原名。",
    ):
        plan = route(text, assess(text))
        assert not plan.check_required
        assert await feasibility.review(object(), text, plan) is plan
    ask.assert_not_called()


async def test_invalid_review_does_not_grant_tools_or_retrieve(monkeypatch):
    query = "甲和乙每个分别20元和30元，两件有优惠，预算最多45元。选哪个？只回一个原名。"
    task = route(query, assess(query))
    assert task.check_required and task.withhold and task.guard_memory
    ask = AsyncMock(return_value="invalid")
    monkeypatch.setattr(signals, "classify_json", ask)
    registry = SimpleNamespace(get=lambda _: object())
    turn = SimpleNamespace(
        service=SimpleNamespace(registry=registry, provider=None, model=None),
        connected=lambda: True,
        reply_to=None,
    )
    assert await feasibility.review(turn, query, task) is task
    ask.assert_awaited_once()
    assert ask.await_args.args[-1] == {"current": query}


async def test_local_override_and_read_only_request_leave_store_unchanged(chat):  # noqa:F811
    ctx, send, _ = chat
    app = ctx.application
    app.preference_store.v5 = app.preferences.p2 = app.preferences.p3 = True
    app.conversation_service.decision_policy = "d4"
    before = await app.preference_store.snapshot()
    for text in (
        "选项有晴空和水纹。这次我选水纹，只回名称。",
        "我自己用，选项有晴空和水纹。这次你来替我挑一个，只答原名。",
    ):
        result = await send(text, "水纹")
        assert not hints(result)
        assert not result["preference_decision"]["event"]
        assert before == await app.preference_store.snapshot()
        assert len(result["requests"]) == 1
