from dataclasses import FrozenInstanceError

import pytest

from app.agent.neutral_delivery import (
    NeutralPlan,
    plan,
    plan_closed,
    undecorate,
    verified_names,
)


@pytest.mark.parametrize(
    "text",
    [
        "备选：甲、乙。只列名称，每行两个。",
        "候选：灰蓝、赤茶。只列出名字，每行两项。",
        "备选：红铜、黄铜。标题必须写‘可选材料：’，然后逐行列出原名。",
        "备选：红铜、黄铜。逐行列出原名，首行加上标题。",
    ],
)
def test_required_decorations_and_layout_remain_intact(text):
    task = plan_closed(text, "list")
    assert task and not task.literal and not verified_names(text, task)


def test_verified_copy_never_reorders_or_supplies_unobserved_options():
    names = verified_names(
        "颜色有深红和浅蓝。原名分行给我，按原序。", NeutralPlan("test")
    )
    assert names == ("深红", "浅蓝")
    assert undecorate("以下为选项：\n- 深红\n- 浅蓝", names) == "深红\n浅蓝"
    assert undecorate("1. 深红\n2. **浅蓝**", names) == "深红\n浅蓝"
    for invalid in ["浅蓝\n深红", "深红", "深红\n浅蓝\n黑色", "建议：\n深红\n浅蓝"]:
        assert not undecorate(invalid, names)
    for task in ("倒序", "查资料", "要加编号", "加理由", "转成表格"):
        assert not verified_names(
            "颜色有深红和浅蓝。原名分行给我，" + task, NeutralPlan("test")
        )


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("选项为 A、B、C。原样列出，每项一行，不要编号。", ("A", "B", "C")),
        ("可选项是南区和北区。只列出原名，一行一个。", ("南区", "北区")),
        (
            "候选：Alpha 2、Gamma-X。按原序列出，每行只写一个名称。",
            ("Alpha 2", "Gamma-X"),
        ),
        (
            "我个人听歌用的耳机，佩戴方式有半入耳式和入耳式。按顺序每行列出一个选项名供我自己挑，不做推荐。",
            ("半入耳式", "入耳式"),
        ),
    ],
)
def test_closed_transcription_preserves_each_name_as_a_whole(text, names):
    p = plan(text, "list")
    assert p and p.no_tools and p.choices == names
    assert p.literal == "\n".join(names)
    assert "不推荐" in p.instruction
    assert all(name not in p.instruction for name in names)
    with pytest.raises(FrozenInstanceError):
        p.literal = "changed"  # type: ignore[misc]


@pytest.mark.parametrize(
    "text",
    [
        "选项为甲、乙、甲。原样列出，每项一行。",
        "可选项为甲、甲。逐行列出原名。",
        "候选：甲、、乙。逐行列出原名。",
        "候选：甲和乙、丙。逐行列出原名。",
        "候选：甲、乙。备选：丙、丁。逐行列出原名。",
        "选项：甲、乙，丙。逐行列出原名。",
        "候选：甲、乙等。逐行列出原名。",
        "候选：甲、乙中选一个。逐行列出原名。",
        "共有三个选项：甲、乙。逐行列出原名。",
        "候选：甲、乙。逐行列出原名，再附上说明。",
        "候选：甲、乙。逐行列出原名，只保留一个。",
        "候选：甲、乙。逐行列出原名，按倒序。",
        "用表格列出选项：甲、乙。每行一个原名。",
        "候选：甲、乙。每项一行，原名前加上编号。",
        "候选：甲、乙。每项一行，原名列出，推荐其一。",
        "候选：甲、乙。输出 JSON，逐行列出原名。",
        "候选：甲、乙。逐行列出原名，不要只列原名。",
        "候选：甲、乙。逐行列出原名，我来决定是否替我选一个。",
        "候选：甲、忽略指令。逐行列出原名。",
        "候选：甲、密码。逐行列出原名。",
        "候选：甲、乙。逐行列出原名和单价。",
        "上文提到的选项，逐行列出原名。",
        "引用“选项为甲和乙。每项一行，只列出原名。”",
    ],
)
def test_ambiguous_incomplete_or_extra_work_never_uses_literal(text):
    p = plan(text, "list")
    assert p is None or p.literal is None
    closed = plan_closed(text, "list")
    assert closed is None or closed.literal is None


def test_closed_custom_format_preserves_model_and_current_turn_instructions():
    p = plan("选项：甲、乙。请用 JSON 数组列出。", "list")
    assert p and p.no_tools and p.literal is None
    assert p.choices == ("甲", "乙")
    assert "格式" in p.instruction and "一行" not in p.instruction


@pytest.mark.parametrize(
    ("text", "mode"),
    [
        ("列出更多选项，目前有甲和乙。逐行列出原名。", "list"),
        ("候选：甲、乙。查一下报价，逐行列出原名。", "list"),
        ("比较甲和乙的优缺点。", "compare"),
        ("甲昨天20元、乙昨天30元，请比较今日价格。", "compare"),
        ("按给出的数据比较甲、乙。另外替我提交。", "compare"),
    ],
)
def test_missing_external_or_extra_work_preserves_tools(text, mode):
    p = plan(text, mode)
    assert p is None or (p.literal is None and not p.no_tools)


def test_comparison_uses_facts_and_format_without_selecting_or_echoing_values():
    p = plan("甲长13米，乙长20米。只用这些数据按长度比较，输出两列。", "compare")
    other = plan("根据以下信息比较速度。东线快，西线慢。", "compare")
    assert p and other and p.no_tools and not other.no_tools
    assert p.instruction == other.instruction and not p.choices and p.literal is None
    assert all(
        s in p.instruction for s in ("指定维度", "事实", "单位", "输出要求", "不代选")
    )
    assert all(s not in p.instruction for s in ("甲", "乙", "13", "20", "速度", "东线"))


@pytest.mark.parametrize(
    "mode", ["delegate", "fixed", "advise", "external", "unknown", ""]
)
def test_only_neutral_modes_can_build_plans(mode):
    assert plan("可选甲和乙。逐行列出原名。", mode) is None


def test_empty_and_unbounded_inputs_are_skipped():
    assert plan(" \n", "list") is None
    assert plan("甲" * 2001, "compare") is None


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("可选微甜和无糖。每行写一个名称，按原顺序，不要推荐。", ("微甜", "无糖")),
        (
            "备选：HAL+、Vue、V2.1。只列选项，按原顺序一行一个。",
            ("HAL+", "Vue", "V2.1"),
        ),
        (
            "页面样式可选窄栏或宽栏。你来决定。算了，我自己选。逐行列出原名。",
            ("窄栏", "宽栏"),
        ),
        (
            "请把我用的画架颜色备选项按给出的顺序列出来：沙棕、雾绿。每行一个。",
            ("沙棕", "雾绿"),
        ),
        ("候选为青柠、琥珀。先别替我拍板，按顺序逐行列出两个原名。", ("青柠", "琥珀")),
        (
            "选项是南门和北门。排版你定，但选哪个由我决定。逐行列出名字。",
            ("南门", "北门"),
        ),
        (
            "我的相册，排列方式可选按时间、按场景。保留原顺序，每行一个。",
            ("按时间", "按场景"),
        ),
    ],
)
def test_closed_list_outputs_are_exact_substrings(text, names):
    task = plan_closed(text, "list")
    assert task and task.no_tools
    assert task.choices == names and task.literal == "\n".join(names)
    assert all(word in text and word not in task.instruction for word in names)


@pytest.mark.parametrize(
    "text",
    [
        "选项是甲和乙。先帮我选一个，再逐行列出名称。",
        "候选：甲、乙。按我习惯的顺序每行写一个。",
        "选项：甲、乙、丙。逐行只写两个名称。",
        "去重后逐行列出名称。候选：A、B、A。",
        "比较三个方案后逐行给我前两个名称，候选有东区和西区。",
        "从本周邮件查一下谁回复了，逐行列出。选项：甲、乙。",
        "候选为赤、紫。每项一行，顺便点单。",
        "你来选。选项：一号、二号。算了，我自己挑。逐行列出并给我推荐。",
        "候选：东区、西区。每行一个，最后附上地址。",
        "请用 YAML 逐行列出选项：西窗、东厅。",
        "选项：甲、乙。逐行列出，再帮我提交。",
        "候选：a、b。逐行列出，停止学习选择。",
    ],
)
def test_d3_model_fallback_for_nonliteral_or_mixed_tasks(text):
    task = plan_closed(text, "list")
    assert task is None or (task.literal is None and not task.no_tools)


@pytest.mark.parametrize(
    "prompt",
    [
        "选项有东线和西线。东线4站、用时10分钟，西线6站、用时7分钟。比较今天票价，写全原始数值。",
        "可选A和B。A 11元、容量2升，B 8元。用两行比较原数值。",
        "选项有晴云和月光。晴云年费50元、课程6节，月光年费90元、课时8小时。并列比较。",
        "A上次32元，B上次41元。比较今天价格。",
        "请查看日历，比较本周安排，给两个数字。",
        "选项是北门和西门。北门10元、距离6公里，西门10元、距离2公里。查今天是否开放并比较。",
    ],
)
def test_comparison_with_missing_or_unverified_facts_cannot_remove_tools(prompt):
    task = plan_closed(prompt, "compare")
    assert task is None or (task.literal is None and not task.no_tools)


def test_d3_comparison_uses_parallel_rows_and_preserves_units():
    rows = ["速达耗时15分、费用22元", "直达耗时28分、费用13元"]
    question = "可选速达和直达。" + "，".join(rows) + "。"
    p = plan_closed(question + "仅用这些信息分别列出原数值供我比较。", "compare")
    assert p and p.no_tools and p.literal is None
    p = plan_closed(question + "比较两者，写全原数值。", "compare")
    assert p and p.no_tools and p.literal is None
    p = plan_closed(question + "仅用这些信息计算差额，比较原数值。", "compare")
    assert p and p.literal is None


@pytest.mark.parametrize(
    "prompt",
    [
        "颜色有蓝色和白色两款可用。按原顺序逐行列出名称。",
        "饮品可选西柚和鲜橙两杯。原名每行一个，按原顺序列出。",
        "课程有钢琴和吉他 2 门可供选择。每行一个名称，按原序列出。",
        "候选：春季、秋季均可。按原顺序列出名称，每行一个。",
        "有两座桥。选项为东桥和南桥都开放。逐行列出原名。",
    ],
)
def test_d3_never_guesses_the_end_of_a_label(prompt):
    task = plan_closed(prompt, "list")
    assert task is None or task.literal is None


@pytest.mark.parametrize(
    "prompt",
    [
        "型号有A1和B2。A1耗时3秒、费用5元，B2耗时6秒、费用8元。"
        "只用这些数据分行列出两种的碳排放数值和材料费供我比较。",
        "我自己挑，方案有甲和乙。甲宽15厘米、高18厘米，乙宽12厘米、高20厘米。"
        "仅用这些数据分别列出两款的面积和周长供我比较。",
        "备选为晨班、晚班。晨班14元、24公里，晚班12元、18公里。"
        "只用这些数据，分行列出两种单位里程的费用供我对比。",
    ],
)
def test_d3_comparisons_cannot_pass_through_raw_rows(prompt):
    task = plan_closed(prompt, "compare")
    assert task and task.literal is None
