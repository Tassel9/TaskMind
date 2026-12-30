"""No catalog, model or database can influence the feasibility proof."""

from dataclasses import FrozenInstanceError

import pytest

from app.agent.choice_constraints import Analysis, analyze


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("候选为向阳和顺流。售价分别为25元和35元。预算上限25元，请选一个。", "向阳"),
        ("蓝队的距离是7米。绿队的距离是12米。距离必须达到10米。", "绿队"),
        ("甲的重量为12克，乙的重量为20克。重量上限为15克。", "甲"),
        ("甲（总价4元，距离12米）和乙（总价5元，距离8米）。距离小于12米。", "乙"),
        (
            "地点如下。\n望春，容量65人，费用70元。\n等风，容量15人，费用50元。\n容量至少45人。",
            "望春",
        ),
        (
            "采样方式有顺序、并行。按这个顺序，耗时分别为20秒和50秒，功率分别为15瓦和6瓦。功率最高10瓦。",
            "并行",
        ),
        ("款式有蓝、紫。厚度分别为2毫米和1毫米。厚度上限1.5毫米。", "紫"),
        ("款式有蓝、紫。厚度分别为0.35毫米和0.01毫米。厚度不低于0.35毫米。", "蓝"),
        ("选项：安静、节能。功率分别为45W和55W。功率超过45W。", "节能"),
        ("可选东门和西门。排除东门，帮我选剩下一项。", "西门"),
        ("选项有白色和青色。青色已售罄，只回答名称。", "白色"),
        (
            "资料类型可选有声文本和视频。时长分别为45分钟和60分钟。最多50分钟。",
            "有声文本",
        ),
        ("甲，耗时15秒，间隔4秒。乙，耗时18秒，间隔2秒。耗时少于18秒。", "甲"),
        ("可选左、右。售价分别为9元和13元。我只有10元钱，不能超。", "左"),
    ],
)
def test_single_constraint(text, name):
    d = analyze(text)
    assert d.winner == name
    assert d.constrained and d.self_contained and name in d.instruction


@pytest.mark.parametrize(
    "text",
    [
        "选项：甲、乙。厚度分别为2毫米和3厘米。厚度最多5毫米。",
        "选项：甲、乙。厚度分别为2毫米和3毫米。厚度最多5厘米。",
        "甲的速度为3米。乙的速度为4米。速度上限3米/秒。",
        "甲的费用为8元。乙的费用未知。预算上限10元。",
        "甲的租金为10元。乙的租金为20元。押金最多15元。",
        "可选甲和乙。费用分别为30元和50元。预算上限40元，同时必须提供发票。",
        "可选甲和乙。费用分别为30元和50元。预算上限40元，需支持退款。",
        "可选甲和乙。费用分别为30元和50元。预算上限40元，费用不低于20元。",
        "选项为甲和乙。费用分别为30元和50元。费用不超过40元且支持返现。",
        "可选白色和青色。白色缺货，青色也缺货。",
        "可选白色和青色。白色缺货，最多20元。",
        "可选远程和线下。请查询最新价格，预算上限50元。",
        "备选：小雨、大雨。时长分别为25分钟和35分钟。时长上限30分钟，改为40分钟。",
        "甲，耗时5分钟，等待2分钟。乙，耗时15分钟，等待7分钟。最多10分钟。",
        "可选甲和乙。时长分别为10分钟和20分钟。时长上限15分钟。乙已售罄。",
        "可选甲和乙。时长分别为10分钟。时长不超过15分钟。",
        "选项是甲和乙。仅列名称。条件是下雨时必须提供雨具。",
        "候选：甲、甲。费用分别为8元和12元。预算最多10元。",
        "可选甲和乙。费用分别为8元和12元。预算为大约10元。",
    ],
)
def test_unproven_cases_do_not_guess(text):
    d = analyze(text)
    assert d.constrained and d.instruction and not d.self_contained
    assert d.winner is None


@pytest.mark.parametrize("rule", ["上限20元", "上限2元", "下限2元", "下限50元"])
def test_ties_and_infeasible_sets_are_distinct_from_unknown(rule):
    d = analyze("备选为西和东。价格分别为5元和8元。价格" + rule + "。")
    assert d.self_contained and d.winner is None
    assert "未确定" in d.instruction or "不满足" in d.instruction


def test_no_constraints_no_injection():
    d = analyze("今天我在甲和乙之间任选，你给我挑一个。")
    assert d == Analysis()
    with pytest.raises(FrozenInstanceError):
        d.constrained = True
