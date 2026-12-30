"""Independent checks on the synthetic user and judge. No network calls."""

import pytest

from tests.eval.daily_preferences import (
    TARGETS,
    checklist,
    matches,
    option_reply,
    score,
    training,
)


def test_selection_follows_visible_order():
    assert option_reply("1. 热饮\n2. 冷饮", "冷饮") == "就选第二种吧。"
    assert option_reply("冷饮\n热饮", "冷饮") == "就选第一种吧。"


@pytest.mark.parametrize(
    "text",
    ["热饮", "冷饮\n冷饮", "推荐热饮\n冷饮", "冷饮 15 元\n热饮 22 元", "热饮或冷饮"],
)
def test_no_forced_feedback_when_options_are_not_comparable(text):
    assert option_reply(text, "冷饮") is None


@pytest.mark.parametrize("case", ["choice", "correction"])
def test_feedback_targets_do_not_leak_into_training_tasks(case):
    a, b = TARGETS[case]
    assert list(training(case, a)) == list(training(case, b))


def test_checklist_checks_entire_draft_and_content():
    assert checklist("1. 浴巾\n2. 泳衣\n3. 拖鞋", "数字编号")
    assert checklist("• 拖鞋\n• 泳衣\n• 浴巾", "无序项目符号")
    assert not checklist("1. 泳衣\n2. 泳衣\n3. 拖鞋", "数字编号")
    assert not checklist("1. 浴巾\n3. 泳衣\n2. 拖鞋", "数字编号")
    assert not checklist("1. 浴巾\n2. 泳衣\n3. 拖鞋", "无序项目符号")
    assert not checklist("- 浴巾\n- 泳衣\n- 拖鞋\n额外建议", "无序项目符号")
    assert not matches("choice", "喜欢热饮还是冷饮？", "热饮")


def test_correct_output_alone_does_not_prove_preference_was_used():
    item = dict(id="p", source="inferred", state="active", support=3, value="冷饮")
    row = dict(
        ok=True,
        text="冷饮",
        decision={"used": []},
        calls=[{"hints": []}],
        persisted_hint=False,
        items=[item],
    )
    score(row, "choice", "冷饮", source="inferred")
    assert row["output_match"] and not row["passed"]
    row["decision"]["used"] = ["p"]
    score(row, "choice", "冷饮", source="inferred")
    assert not row["passed"]
    row["calls"][0]["hints"] = ["冷饮"]
    score(row, "choice", "冷饮", source="inferred")
    assert row["passed"]
    item["support"] = 2
    score(row, "choice", "冷饮", source="inferred")
    assert not row["passed"]
    score(row, "choice", "冷饮", require_match=False)
    assert not row["policy_match"]
