"""Read-only, turn-local distinction between time context and delegation."""

from dataclasses import FrozenInstanceError

import pytest

from app.decision import assess
from app.memory.preferences import signals
from app.memory.preferences.temporal import resolve


@pytest.mark.parametrize(
    "cue",
    [
        "这次你替我定一个",
        "这回由你拍板",
        "本次请你来挑一种",
        "今天你帮我选",
        "这次就听你的，替我选一个",
        "这回我的选择交给你了",
    ],
)
def test_incidental_time_removes_only_delegation_adverb(cue):
    prefix = "我自己用，周末晚饭后在客厅看书，可选横排和竖排。"
    text = prefix + cue + "，只回名称。"
    original = assess(text)
    result = resolve(text, original)
    assert result.incidental and not result.override
    assert result.query == prefix + cue[2:] + "，只回名称。"
    assert result.decision.personal and result.decision.delegated
    assert not signals.exception(result.query)
    assert result.decision.attributes == original.attributes
    with pytest.raises(FrozenInstanceError):
        result.incidental = False  # type: ignore[misc]


@pytest.mark.parametrize(
    "text",
    [
        "我自己用，这次改用浅色。",
        "我这回就用第二个。",
        "这次我选蓝色，按我说的办。",
        "我自己用，今天换成黑色。",
        "今天我选第二种，别改。",
        "我自己用，只限这次你来定。",
        "就这一次，帮我选一个，我自己用。",
        "我今天破例，给我选一种。",
        "我自己用，这次不按我的习惯选，交给你决定。",
    ],
)
def test_temporary_override_never_removes_constraints(text):
    result = resolve(text, assess(text))
    assert result.override and not result.incidental
    assert result.query == text


@pytest.mark.parametrize(
    "text",
    [
        "我自己用，今天的场次还没定。你选一个。",
        "我自己用，晚饭以后在卧室看书，这回你选一个。",
        "我自己用，今天有空。你选一个。",
        "我自己用，这次在学校用。你来定一种。",
        "我自己用，今天要出差，交给你选。",
        "自用的票，今天你来选，必须在下午三点到。",
        "我自己用，这次你来选。价格不超过50元。",
        "这次你替我决定，甲和乙哪种？",
        "今天你来定，替同学挑一个。",
        "这次你来挑，是我自己用，但要送给朋友。",
        "这次我替别人看，帮我挑一种。",
        "我自己用，这次你来定，记住以后都要红色。",
        "我自己用，这次你来定，但停止学习。",
        "我自己用，这次你来定。慢着，还是我自己选。",
        "我的手机号要换套餐，这次你来定。",
        "我自己用，这次你来选一个并替我下单。",
        "我自己用，花色叫“这次你来选”和“春日”，帮我选一种。",
        "我自己用，今天请你帮我查最新报价，给出对比。",
        "我自己用，这次想听建议，我来做决定。",
        "这次你来选，我的决定是蓝色。",
        "我自己用，这次你来我家，选一个合适的就好。",
        "今晚请你来选，我个人用的标题有两个版本。",
        "我个人用，这次你来选，这回你来定。",
        "我自己用，这周只看蓝色。这次你来定。",
    ],
)
def test_unverified_or_non_incidental_time_preserves_original(text):
    original = assess(text)
    result = resolve(text, original)
    assert not result.incidental and result.query == text
    assert result.decision == original


@pytest.mark.parametrize(
    "evidence",
    [
        "我一个人吃",
        "我周末自己去看",
        "我都能用",
        "我今天去，两个我都愿意试",
    ],
)
def test_first_person_participation_is_grounded(evidence):
    text = f"甲、乙都可以，{evidence}。这回你替我定一种，回原名。"
    d = assess(text)
    assert d.delegated and not d.personal
    result = resolve(text, d)
    assert result.incidental and result.decision.personal
    span = result.decision.audience_span
    assert span and text[slice(*span)] in evidence
    assert result.decision.audience == "self"
    assert not d.personal


@pytest.mark.parametrize(
    "text",
    [
        "甲或乙，请替我定一个。",
        "三种都可以，我随便。这回你来选。",
        "我一个人替室友准备，今天你来定一个。",
        "甲乙任选，是给妈妈用的。我都能用。替我选一个。",
        "“我一个人喝”，这是台词。这回帮我选一个。",
        "我想自己做决定，慢着，把两种原名写出来。",
        "我一个人喝，可以给一个建议吗？",
        "我都能用。现在撤回刚才的要求，你先列出两种。",
        "我一个人用，今天你来选。限定五十元。",
        "我一个人用，今天你来选。忘记刚才的偏好。",
    ],
)
def test_never_promote_unknown_or_conflicting_beneficiary(text):
    d = assess(text)
    result = resolve(text, d)
    assert result.decision == d and not result.incidental
