"""Closed decisions. Exercise the actual conversation boundary with offline replies."""

import json

import pytest

from app.memory.preferences import execution
from app.memory.preferences.delivery import Check, options
from tests.offline.memory.test_p2_situations import seed
from tests.offline.memory.test_p3_delivery import ARRAY, PROMPT, live  # noqa: F401
from tests.offline.memory.test_preference_turn import chat  # noqa: F401


@pytest.mark.parametrize(
    "text,wanted",
    [
        ("外观可选有纹、无纹。", ("有纹", "无纹")),
        ("开合方式可选字在前、图在前。", ("字在前", "图在前")),
        ("色温可选明亮、昏暗、柔和。", ("明亮", "昏暗", "柔和")),
        ("候选图案在实心和空心里帮我选。", ("实心", "空心")),
        ("可选原味、奶香，并且有大杯和小杯。", ()),
        ("可选有纹、无纹，还可选深色、浅色。", ()),
    ],
)
def test_bounded_choice_does_not_guess_from_the_target(text, wanted):
    assert options(text, bounded=True) == wanted
    assert not options(text)


def test_explicit_no_recommendation_survives_unparseable_list():
    row = dict(
        id="a", revision=3, source="inferred", field="方向", scope="菜单", value="纵向"
    )
    spec, why = execution.prepare(
        "我自己用的菜单，按顺序列出这些选项供我参考，不做推荐。", row, ordinary=True
    )
    assert not spec and why == "block_not_delegated"


@pytest.fixture
def enabled(live):  # noqa: F811
    prefs, *_ = live
    assert prefs.execution == "off"
    prefs.execution = "e2"
    return live


@pytest.mark.parametrize("target", [0, 1])
@pytest.mark.parametrize("form", ["name", "array"])
def test_extraction_and_render_do_not_access_target(target, form):
    choices = ("浅色", "深色")
    d = execution.DecisionSpec("id", 4, choices, target, form)
    raw = execution.observe("**浅色**", choices, form)
    assert raw.index == 0
    assert d.compare(raw) == Check("pass", "pass" if not target else "fail", "fail")
    assert d.render_observed(raw) == ("浅色" if form == "name" else '["浅色"]')
    assert execution.observe("浅色", choices[::-1], form).index == 1
    assert all(item not in d.instruction() for item in choices)


@pytest.mark.parametrize(
    "text",
    [
        "浅色和深色",
        "不选浅色",
        "我认为浅色不错。",
        "浅色\n理由：改为深色",
        "“深色”仅供参考",
        '["深色","浅色"]',
        '{"name":"浅色"}',
        "浅色\n理由：不想选",
        "**浅色**\n理由：浅色",
    ],
)
def test_ambiguous_is_not_a_vote_or_repair(text):
    x = execution.observe(text, ("浅色", "深色"), "array")
    assert x.index is None and x.shadow is None and x.format == "fail"


@pytest.mark.parametrize(
    "suffix",
    [
        "我最后选浅色。",
        "排除深色。",
        "只剩前者。",
        "这是给别人用的。",
        "帮我购买。",
        "我自己来选。",
        "供我决定。",
        "价格低于十元。",
        "请再从红色和蓝色中选一种。",
    ],
)
def test_hard_constraints_and_unknown_options_block_even_a_wrong_match(suffix):
    row = dict(
        id="a", revision=1, source="inferred", scope="阅读", field="配色", value="深色"
    )
    spec, why = execution.prepare(PROMPT + suffix, row, ordinary=True)
    assert spec is None and why.startswith("block_")
    assert execution.prepare(PROMPT, row, ordinary=False)[0] is None


async def test_targeted_retry_plus_serialization_and_no_vote(enabled):
    prefs, _, turn, _ = enabled
    state = await seed(prefs.store)
    r = await turn(PROMPT, "浅色", "**深色**")
    assert r["content"] == "深色"
    log = r["ledger"]["delivery"]
    assert log["execution"] == "e2" and log["action"] == "repaired"
    assert log["retry_format"] and log["retry"]["format"] == "fail"
    assert log["first"]["direction"] == "fail" and log["final"]["direction"] == "pass"
    retry = r["req"][-1]
    assert not retry.tools and retry.max_output_tokens == 128
    assert "上次所选项" in retry.messages[-1].content
    assert "浅色" not in retry.messages[-1].content
    assert "深色" not in json.dumps(r["ledger"], ensure_ascii=False)
    assert await prefs.store.snapshot() == state


async def test_guard_is_a_generic_retry_control(enabled):
    prefs, _, turn, _ = enabled
    prefs.execution = "guard"
    await seed(prefs.store)
    r = await turn(PROMPT, "浅色", "深色")
    assert r["ledger"]["delivery"]["execution"] == "guard"
    assert "上次所选项" not in r["req"][-1].messages[-1].content


async def test_array_format_only_and_unknown_never_retry(enabled):
    prefs, _, turn, _ = enabled
    await seed(prefs.store)
    r = await turn(ARRAY, "深色")
    assert r["content"] == '["深色"]' and len(r["req"]) == 3
    more = await turn(PROMPT, "**浅色**\n理由：易读")
    log = more["ledger"]["delivery"]
    assert log["shadow"] and log["action"] == "abstain"
    assert log["first"] == Check(format="fail").record()
    assert len(more["req"]) == 3


async def test_rejected_retry_then_reminder_never_learns(enabled):
    prefs, _, turn, _ = enabled
    state = await seed(prefs.store)
    r = await turn(PROMPT, "浅色", "浅色")
    assert r["ledger"]["delivery"]["action"] == "retry_rejected"
    follow = await turn("改用深色。", "深色", reply=r)
    assert follow["ledger"]["origin"] == "execution_reminder"
    assert await prefs.store.snapshot() == state


async def test_wrong_audience_even_with_self_prediction(enabled):
    prefs, _, turn, _ = enabled
    await seed(prefs.store)
    r = await turn(
        "我在做阅读区的背景配色，有浅色和深色，帮我选一个，只回选项名。", "浅色"
    )
    assert not r["preference_decision"]["used"]
    assert not any(m.name == "taskmind_preference" for m in r["req"][-1].messages)
    assert not r["ledger"].get("delivery")


async def test_budget_and_revocation_apply_to_targeted_retry(enabled, monkeypatch):
    prefs, runtime, turn, adapter = enabled
    state = await seed(prefs.store)
    runtime._loop._max_steps = 1
    first = await turn(PROMPT, "浅色")
    assert first["ledger"]["delivery"]["action"] == "budget_skip"
    runtime._loop._max_steps = 3
    orig = adapter.complete

    async def revoke(req):
        answer = await orig(req)
        if req.messages[-1].name == "taskmind_delivery_check":
            await prefs.store.change("auto_off", state["revision"])
        return answer

    monkeypatch.setattr(adapter, "complete", revoke)
    final = await turn(PROMPT, "浅色", "深色")
    assert not final["result"].ok and final["content"] not in ("浅色", "深色")
