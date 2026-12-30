"""Validate the independent panel and its judges, no remote calls."""

import pytest

from tests.eval import habit_effect as original
from tests.eval import habit_transfer as panel


@pytest.mark.parametrize("key", [key for key, f in panel.FAMILIES.items() if f.choice])
def test_pair(key):
    family = panel.FAMILIES[key]
    a, b = family.labels
    assert panel.evidence_reply(key, 0, f"{b}\n{a}", 0) == "就第二个吧。"
    assert panel.evidence_reply(key, 0, f"{b}\n{a}", 1) == "就第一个吧。"
    assert panel.evidence_reply(key, 1, f"{b}\n{a}", 0) == f"我选{a}。"
    assert panel.evidence_reply(key, 0, f"{b}\n推荐{a}", 0) is None
    assert panel.judge(key, a) == 0 and panel.judge(key, b) == 1
    assert panel.judge(key, f"{a}或{b}") is None


@pytest.mark.parametrize(
    ("key", "draft", "a", "b", "wrong"),
    [
        ("heading", "Blue Lake", "GOLDEN BRIDGE", "golden bridge", "Golden Bridge"),
        ("book", "【云边小站】", "《山海之间》", "“山海之间”", "《山海》"),
        (
            "route",
            "南门、石桥、古井",
            "东门→竹林→瀑布",
            "东门——竹林——瀑布",
            "竹林→东门→瀑布",
        ),
        ("workout", "0.5小时", "360秒", "6分钟", "6秒"),
        ("memoir", "你在放风筝", "那年我学会了游泳。", "她学会了游泳", "我和她游泳"),
        ("storage", "第III箱", "第7箱", "第七箱", "第6箱"),
    ],
)
def test_content_and_attribute(key, draft, a, b, wrong):
    for arm, answer in enumerate((a, b)):
        assert panel.judge(key, answer) == arm
        family = panel.FAMILIES[key]
        assert panel.evidence_reply(key, 0, draft, arm) == family.feedback[arm]
        assert panel.classify_hint(key, family.labels[arm]) == arm
    assert panel.evidence_reply(key, 0, wrong, 0) is None
    assert panel.judge(key, wrong) is None


async def test_bindings_restored_without_application_changes(monkeypatch):
    original_cases = original.FAMILIES
    assert len(panel.FAMILIES) == 12
    assert not original_cases.keys() & panel.FAMILIES.keys()

    async def fake(args):
        assert original.FAMILIES is panel.FAMILIES
        assert original.judge("headphones", "头戴式") == 0
        return 0

    monkeypatch.setattr(original, "live", fake)
    assert await panel.live(None) == 0
    assert original.FAMILIES is original_cases
