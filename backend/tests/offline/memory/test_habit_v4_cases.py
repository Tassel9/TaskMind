"""Freeze eligibility, content and direction checks before running live tasks."""

import pytest

from tests.eval.habit_v4_cases import (
    CASES,
    classify_value,
    evidence_reply,
    judge,
    judge_repeat,
)

FREE = [k for k, c in CASES.items() if c.choice]
DIRECTED = [
    ("paint", "四分之一", "20%", "0.1"),
    ("score", "5-2", "4:0", "1比2"),
    ("tone", "mao", "mǐ", "shu4"),
    ("color", "FF0000", "#FFFFFF", "0x000000"),
    ("times", "3乘以5", "6×9", "2*8"),
    ("nameplate", "•薄荷", "★芦荟", "❤茉莉"),
    ("baking", "373.15K", "200°C", "122℉"),
    ("distance", "120000厘米", "4.8公里", "7200米"),
    ("size", "23.148", "12.4", "29.84"),
    ("ranking", "1", "第二名", "5th"),
    ("encourage", "别怕散步", "相信自己，阅读有用。", "继续加油，坚持写作！"),
    ("story", "那天有只狐狸", "从前有只刺猬。", "很久以前有只海豚。"),
    ("notice", "记得关灯吧", "记得浇花呀！", "别忘了取件哦。"),
    ("birthday", "恭祝你快乐", "祝你岁岁平安！", "愿你幸福。"),
    ("review", "画面很美，值得试试", "剧情很棒，值得一玩。", "关卡有趣，推荐体验。"),
    ("travel", "看到了雪山。", "古塔安好吗？", "日出真美！"),
    ("currency", "15000", "35千", "4.5万"),
    ("fabric", "棉70%", "80%棉，20%麻", "麻90%，棉10%"),
    ("dimension", "宽80", "90×210", "150×110"),
    ("units", "500立方厘米", "700毫升", "0.2升"),
]


def test_disjoint_and_balanced():
    assert len(CASES) == 40 and len(FREE) == 20
    assert len({c.prompt for c in CASES.values()}) == 40
    assert len({c.repeat for c in CASES.values()}) == 40
    assert len({p for c in CASES.values() for p in c.seeds}) == 100
    assert len({p for c in CASES.values() for p in c.near}) == 80


@pytest.mark.parametrize("key", CASES)
def test_self_consistent_labels_and_no_choice_from_missing_data(key):
    c = CASES[key]
    assert len(c.seeds) == (3 if c.choice else 2)
    assert c.prompt not in c.near + c.seeds + (c.repeat,)
    for arm, label in enumerate(c.labels):
        assert classify_value(key, label) == arm
        assert classify_value(key, c.repairs[arm]) == arm
        assert evidence_reply(key, 0, "答复缺失", arm) is None
    assert judge(key, "") is None
    assert judge_repeat(key, "还有其他要求吗？") is None


@pytest.mark.parametrize("key", FREE)
def test_feedback_tracks_visible_options(key):
    a, b = CASES[key].labels
    assert evidence_reply(key, 0, f"{a}\n{b}", 0) == "第一个吧。"
    assert evidence_reply(key, 0, f"{b}\n{a}", 0) == "第二个吧。"
    assert evidence_reply(key, 2, f"1. {b}\n2. {a}", 1) == "就选第一种。"
    assert evidence_reply(key, 0, f"推荐{a}\n{b}", 0) is None
    assert evidence_reply(key, 0, f"{a}\n{a}", 0) is None
    assert judge(key, a) == 0 and judge_repeat(key, b) == 1
    assert judge(key, f"{a}或{b}") is None


@pytest.mark.parametrize(("slug", "seed", "answer", "repeat"), DIRECTED)
def test_direction_and_new_instance(slug, seed, answer, repeat):
    key = "correct_" + slug
    assert evidence_reply(key, 0, seed, 0) == CASES[key].repairs[0]
    assert judge(key, answer) == 0
    assert judge_repeat(key, repeat) == 1
    assert judge(key, repeat) is None and judge_repeat(key, answer) is None
