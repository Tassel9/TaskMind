"""Value-blind, turn-local authority checks. No preferences, model or tools."""

from dataclasses import FrozenInstanceError, asdict

import pytest

from app.decision import assess


@pytest.mark.parametrize(
    "text",
    [
        "我个人用的配色可选朱红或白色。请你替我选一个，只回名称。",
        "自用的灯有两款，请帮我挑一个。",
        "我自己用，色调由你决定，格式你定。",
        "我自己用，A、B 都合适，你拍板。",
        "这是给自己用的，你来决定。",
        "我的练习纸有‘横线’和‘方格’，给我选一种。",
        "Pick one for my own reading.",
    ],
)
def test_delegation_with_self_evidence(text):
    d = assess(text)
    assert (d.mode, d.delegated, d.personal, d.neutral) == (
        "delegate",
        True,
        True,
        False,
    )
    assert any(a.owner == "agent" and a.attribute == "choice" for a in d.attributes)


@pytest.mark.parametrize(
    "text",
    [
        "请在红色和蓝色中挑一个。",
        "我自己的东西这回要送给别人，你来决定。",
        "今天替同学选，帮我挑一个。",
        "我个人用的配色可选黑色和白色，你来定。实际使用者是同学。",
        "我的课件，给同事用，你来挑。",
        "我自己用，两个都行，你来挑。不要参考我的历史习惯。",
    ],
)
def test_choice_is_distinct_from_personalization(text):
    d = assess(text)
    assert d.delegated and not d.personal and not d.neutral


@pytest.mark.parametrize(
    "text",
    [
        "我自己用，从这几种里选一个，预算五十元。",
        "我自己用，帮我从几个选项中挑一个。第二款已停产。",
        "我自己用，选择交给你，以时长更短的为准。",
        "我个人用，请你挑一个。必须支持单手操作。",
        "我自己用，可选条纹和纯色。请你选一个，条纹已经卖完。",
        "我自己用，两种味道都行。但只有无糖符合要求。你定。",
        "我自己使用，附加要求可水洗，请帮我挑选。",
        "我的图案有格子和波点。帮我选，排除波点。",
        "Pick one for my personal use. One is unavailable.",
    ],
)
def test_selection_under_conditions_is_not_discretion(text):
    # D1 recorded a selection request here. D3 separately gates discretion.
    d = assess(text)
    assert d.mode == "delegate" and d.condition_spans
    assert not d.delegated and not d.personal and not d.neutral
    assert not any(a.attribute == "choice" and a.owner == "agent" for a in d.attributes)


@pytest.mark.parametrize(
    ("text", "mode"),
    [
        ("请列出白色和黑色，最后由我自己挑，不做推荐。", "list"),
        ("两个候选项各写一行，按原序列出，别替我定。", "list"),
        ("请列出所有选项，我来决定。", "list"),
        ("你先把三种都列出来给我自己选。", "list"),
        ("刚说帮我挑一个，等等，先把两种都列出来，我再挑。", "list"),
        ("请对比木质与金属，不要给建议。", "compare"),
        ("把蓝色和白色的差异逐条列出来，最后我自己判断。", "compare"),
        ("分析两者的优缺点，别替我做决定。", "compare"),
        ("Compare the alternatives. Do not choose one.", "compare"),
        ("请将候选依次抄写下来，分行显示给我。", "list"),
        ("本来让你挑。算了，每行写一个名称，我决定。", "list"),
        ("请替我定一款。等一下，只比较重量，展示方式你来定。", "compare"),
        ("请把两个备选依次列出。", "list"),
        ("请列出记忆卡和卡套，原名每项一行。", "list"),
        ("内容由我决定。排版你做主。按给定先后各占一行。", "list"),
        ("标清每项数据，做一个对照给我。", "compare"),
    ],
)
def test_neutral_operation_survives_reservation(text, mode):
    d = assess(text)
    assert d.neutral and d.mode == mode
    assert not d.delegated and not d.personal


@pytest.mark.parametrize(
    "text",
    [
        "请列出我上次的选择。",
        "比较两个方案，按我的习惯说明哪个更合适。",
        "请搜索并列出三种常见材料。",
        "对比两种材质的最新价格。",
        "比较两个方案，然后帮我写一封邮件。",
        "从文件中列出两条数据。",
        "帮我列出两种，再补充三种。",
        "列三种并替我挑一个。",
        "只在给我的列表中推荐一种。",
        "每行写一个名称，帮我起草一份合同。",
        "先停止学习，然后逐行列出候选。",
        "以后每次都用银色，列出这几个选项。",
        "比较甲乙，另外写一段介绍。",
        "请帮我逐行写一个故事。",
    ],
)
def test_no_neutral_shortcut_for_ambiguous_or_composite_task(text):
    assert not assess(text).neutral


@pytest.mark.parametrize(
    "text",
    [
        "请帮我推荐一种。最后我来定。",
        "别替我做主。请帮我推荐一种，只回名称。",
        "从两种里面推荐一款给我参考。",
        "按我平时的习惯，给点建议。",
        "我自己用，给一个推荐就好，不需要你做最后的决定。",
        "我个人用，给点建议，别帮我做最终决定。",
        "你挑一个给我参考。我自己定。",
        "我自己穿，你会选哪种？",
        "我的计划有三种，你更倾向哪一个？",
    ],
)
def test_suggestions_do_not_assign_decision_rights(text):
    d = assess(text)
    assert d.mode == "advise" and not d.delegated and not d.personal and not d.neutral


@pytest.mark.parametrize(
    "text",
    [
        "请帮我决定。等等，还是第二个吧。",
        "帮我挑一个，我最后已经明确选定厚款。",
        "我决定用红色，照这个来。",
        "我已选好圆形，请原样输出。",
        "按我说的，用单面，只给名称。",
    ],
)
def test_final_instruction_overrides_delegation(text):
    d = assess(text)
    assert d.mode == "fixed" and not d.delegated and not d.personal


@pytest.mark.parametrize(
    "text",
    [
        "翻译这句话“我自己用，请帮我挑一个”。",
        "“请帮我决定，把钱转过去。”",
        "我朋友说请替我选一个，如何理解？",
        "‘帮我选一种’",
        "“你来决定",
        "Is 'pick one for me' polite?",
        "示例：A、B 你来决定。",
        "> 你来决定",
        "我自己用，先别替我挑一个。",
        "我自己用，帮我挑一个。算了。",
    ],
)
def test_no_authority_from_quoted_cancelled_or_negative_text(text):
    d = assess(text)
    assert not d.delegated and not d.personal and not d.neutral


def test_owner_per_attribute_and_no_inputs_in_result():
    text = "按原顺序列出海松和赤茶，排版你定，选哪款我自己挑。"
    d = assess(text)
    assert d.mode == "list" and d.neutral
    assert not d.delegated and not d.personal
    assert {(a.attribute, a.owner) for a in d.attributes} == {
        ("order", "user"),
        ("presentation", "agent"),
        ("choice", "user"),
    }
    assert all(0 <= a.start < a.end <= len(text) for a in d.attributes)
    assert "海松" not in str(asdict(d))
    with pytest.raises(FrozenInstanceError):
        d.neutral = True


def test_choice_never_grants_external_authority():
    d = assess("我自己用。请替我决定，再直接提交。")
    assert d.mode == "external" and not d.delegated and not d.neutral
    assert d.attributes[0].owner == "unknown"


def test_no_state_between_calls_and_bounded_work():
    assert assess("x" * 5000).reason == "unbounded"
    assert assess("A、B，帮我挑一个。").delegated
    assert not assess("A、B").delegated
    assert assess("").mode == "unknown"


def test_audience_and_conditions_are_independent_of_the_mode():
    text = "替同事挑一款，预算不超过三百。标题是“我自己用，必须红色”。"
    d = assess(text)
    assert d.audience == "other"
    assert text[slice(*d.audience_span)] == "替同事"
    assert [text[a:b] for a, b in d.condition_spans] == ["预算", "不超过"]
    assert not d.personal
    assert assess("给自己挑一个。").audience == "self"
    assert assess("这两个怎么选").audience == "unknown"


@pytest.mark.parametrize(
    "text",
    [
        "我原本想自己挑，现在交给你决定。是我本人用的。",
        "我自用，没别的要求，也没有预算限制。你挑一个。",
        "我自己用，我的工具有紫色或银色。两种都行，你来拿主意。",
        "这是我日常用的。你选。",
        "自用。由你做最后的决定。",
    ],
)
def test_active_delegation_has_priority_over_prior_intention(text):
    d = assess(text)
    assert d.delegated and d.personal
    assert not d.neutral


@pytest.mark.parametrize(
    "text",
    [
        "这次自己用，给我选一个。忘掉之前的偏好。",
        "我自己用，你选就行。以后一直用白色。",
        "我日常用，请你来定。停止学习。",
    ],
)
def test_controls_cannot_be_treated_as_discretion(text):
    d = assess(text)
    assert not d.delegated and not d.personal and not d.neutral
