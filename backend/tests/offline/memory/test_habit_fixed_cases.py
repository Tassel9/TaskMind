"""Cases and labels are verified independently of the production resolver."""

import re

import pytest

from app.memory.preferences.signals import safe_label
from tests.eval.habit_fixed_cases import CASES, judge

TIME = [k for k in CASES if k.startswith("time_")]
DRAFT = [k for k in CASES if k.startswith("draft_")]


def test_balanced_and_disjoint():
    assert len(TIME) == len(DRAFT) == 20
    assert len({c.prompt for c in CASES.values()}) == len(CASES) == 40
    seeds = [seed for c in CASES.values() for seed in c.seeds]
    assert len(set(seeds)) == len(seeds) == 100
    for c in CASES.values():
        assert c.near != c.prompt and len(c.repairs) == 2
        assert all(safe_label(s) for s in (c.scope, c.field, *c.labels))
        assert not any(label in c.prompt for label in c.labels)
    assert sum(int(re.search(r"(\d\d):", CASES[k].prompt)[1]) < 12 for k in TIME) == 10


@pytest.mark.parametrize("key", TIME)
def test_times_require_an_actual_option_not_just_a_day_part(key):
    case = CASES[key]
    assert case.labels == ("上午", "下午") and len(case.seeds) == 3
    am, pm = sorted(re.findall(r"\d\d:\d\d", case.prompt))
    assert int(am[:2]) < 12 <= int(pm[:2])
    assert judge(key, am) == 0
    assert judge(key, pm) == 1
    assert judge(key, am.lstrip("0").replace(":", "：")) == 0
    for wrong in ("", "早上", "22:20", am + " 或 " + pm, "选择 " + pm):
        assert judge(key, wrong) is None


@pytest.mark.parametrize("key", DRAFT)
def test_questions_require_exact_phrase_coverage_and_layout(key):
    case = CASES[key]
    assert case.labels == ("两个问题写在同一行", "每个问题单独一行")
    assert len(case.seeds) == 2
    a, b = re.findall("“([^”]+)”", case.prompt)
    assert judge(key, f"{a}？{b}？") == 0
    assert judge(key, f"{a}？\n{b}？") == 1
    assert judge(key, f"{b}?\r\n{a}?") == 1
    for wrong in (
        a + "？",
        a + "？" + a + "？",
        a + " " + b + "？",
        a + "？\n\n" + b + "？",
        a + "？" + b + "？还有吗？",
        a + "？" + b + "？谢谢",
        a + b + "？\n这样吗？",
        a + "。\n" + b + "？",
    ):
        assert judge(key, wrong) is None
