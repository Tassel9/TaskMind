"""Evidence and structural validation with synthetic model replies only."""

import json

import pytest

from app.memory.preferences import signals
from app.memory.preferences.diagnostics import capture
from tests.offline.agent.test_agent_runtime import fake_registry, model_response


async def classify(
    *answers,
    text="第二个",
    request="给我列出两种花卉供我选",
    visible="月季\n百合",
    catalog=(),
):
    registry, adapter = fake_registry(
        [model_response(content=json.dumps(a, ensure_ascii=False)) for a in answers]
    )
    with capture() as log:
        result = await signals.analyze(
            registry, "fake", None, text, request, visible, catalog
        )
    calls = [json.loads(r.messages[-1].content) for r in adapter.requests]
    assert len(calls) <= 2
    return result, calls, log


PICK = dict(kind="choose", options=["月季", "百合"], selected=2, value="百合")
LABEL = dict(category="花卉", field="同类对象选择")


@pytest.mark.parametrize("detailed", [False, True])
async def test_both_first_passes_recover_only_the_missing_attribute(detailed):
    registry, adapter = fake_registry(
        [
            model_response(content=json.dumps(item, ensure_ascii=False))
            for item in (PICK, LABEL)
        ]
    )
    result = await signals.analyze(
        registry,
        "fake",
        None,
        "第二个",
        "给我列出两种花卉供我选",
        "月季\n百合",
        [],
        detailed=detailed,
    )
    first, recovery = adapter.requests
    assert first.messages[0].content == (
        signals._PROMPT if detailed else signals._STANDARD
    )
    assert recovery.messages[0].content == signals._SCOPE
    assert "第二个" not in recovery.messages[-1].content
    assert (result.kind, result.value, result.field) == (
        "choose",
        "百合",
        "同类对象选择",
    )


async def test_recover_scalar_after_verifying_choice_no_direction_in_retry():
    other = dict(PICK, selected=1, value="月季")
    first, calls, _ = await classify(other, LABEL, text="第一个")
    second, calls2, log = await classify(PICK, LABEL)
    assert (
        calls[1]
        == calls2[1]
        == {
            "request": "给我列出两种花卉供我选",
            "options": ["月季", "百合"],
            "field": "",
            "catalog": [],
        }
    )
    assert (first.value, second.value) == ("月季", "百合")
    assert first.field == second.field == "同类对象选择"
    assert first.scope == second.scope == "花卉"
    assert any(row["reason"] == "recover_labels" for row in log)
    assert "百合" not in str(log) and "花卉" not in str(log)


@pytest.mark.parametrize(
    "change",
    [
        {"selected": 1},
        {"value": "月季"},
        {"options": ["百合", "月季"]},
        {"options": ["百合"]},
        {"quote": "虚构文字"},
        {"value": "自动下单"},
    ],
)
async def test_invalid_selection_never_triggers_recovery(change):
    result, calls, log = await classify(PICK | change)
    assert result.kind == "none" and len(calls) == 1
    assert log[-1]["stage"] == "validation"


@pytest.mark.parametrize(
    "change",
    [
        {"field": "花费偏好"},
        {"field": ""},
        {"category": "花期"},
        {"condition": "节假日"},
        {"target": 123},
        {"category": "短文类型和用途"},
    ],
)
async def test_recovery_cannot_invent_attribute_scope_or_conditions(change):
    result, calls, _ = await classify(PICK, LABEL | change)
    assert result.kind == "none" and len(calls) == 2


async def test_existing_target_cannot_supply_unrelated_limitation():
    source = {"scope": "周末花卉", "field": "同类对象选择"}
    pick = dict(PICK, scope="花卉", field="同类对象选择", target=1)
    result, _, log = await classify(pick, catalog=[source])
    assert result.kind == "none" and log[-1]["reason"] == "incompatible_target"


async def test_selection_cannot_be_relayed_as_a_field_label():
    result, calls, log = await classify(dict(PICK, scope="花卉", field="偏爱百合"))
    assert result.kind == "none" and len(calls) == 1
    assert log[-1]["reason"] == "value_as_label"


async def test_output_format_itself_can_be_the_corrected_property():
    text = "改成只给答案"
    result, _, _ = await classify(
        dict(kind="correct", scope="问答", field="回复格式", value="只给答案"),
        text=text,
        request="一道问答题",
        visible="题解和答案",
    )
    assert result.kind == "correct" and result.value == "只给答案"


async def test_format_placeholder_replaced_only_with_source_backed_label():
    result, calls, _ = await classify(
        dict(
            kind="correct", scope="短文类型和用途", field="标记方式", value="改成序号"
        ),
        dict(category="购物清单"),
        request="整理一份购物清单",
        text="改成序号",
        visible="- 胶水\n- 画纸",
    )
    assert result.scope == "购物清单" and result.field == "标记方式"
    assert result.value == "序号" and "序号" not in str(calls[1])
    assert not signals.usable_labels("短文类型和用途", "格式")


@pytest.mark.parametrize(
    ("text", "observed", "expected"),
    [
        ("改成百合，只写所选选项。", "改成百合，只写所选选项", "百合"),
        ("改选百合，只回复选项的名称", "百合", "百合"),
        ("改成百合", "改成百合", "百合"),
        ("去掉称呼，直接提问", "直接提问", "去掉称呼，直接提问"),
        ("改用短句，只写一行", "改用短句", "改用短句，只写一行"),
        ("改成只给答案", "只给答案", "只给答案"),
    ],
)
def test_turn_wrapper_excluded_without_dropping_format_requirement(
    text, observed, expected
):
    p = signals.Proposal(kind="correct", value=observed, scope="个人消息", field="呈现")
    assert signals._anchor(p, text).value == expected


async def test_exact_normalized_target_lookup_preserves_direction_and_kind():
    row = dict(scope="花卉", field="同类对象选择", value="百合", state="observing")
    result, calls, _ = await classify(
        dict(kind="correct", scope="花卉", field="同类对象选择", value="改成百合"),
        text="改成百合，只写所选选项",
        visible="月季",
        catalog=[row],
    )
    assert len(calls) == 1
    assert result.target == 1 and result.kind == "correct" and result.value == "百合"


async def test_exact_existing_scope_can_have_two_separate_source_phrases():
    row = dict(scope="私人手账封面", field="底色", value="青色", state="observing")
    result, calls, events = await classify(
        dict(
            kind="correct",
            target=1,
            scope=row["scope"],
            field=row["field"],
            basis=row["scope"],
            value="青色",
        ),
        text="改成青色",
        request="给私人手账画一个封面，先用灰色。",
        visible="灰色",
        catalog=[row],
    )
    assert result.target == 1 and len(calls) == 1
    assert any(e["reason"] == "source_parts" for e in events)


@pytest.mark.parametrize(
    "source_request",
    [
        "给私人手账画个图案。封面保持原样。",
        "为私人手账画图，不要封面",
        "封面留给私人手账",
        "给私人手账画插图",
        "私人手账和封面分别处理",
    ],
)
async def test_split_source_cannot_cross_negation_boundary_or_object(source_request):
    row = dict(scope="私人手账封面", field="底色", value="青色", state="observing")
    result, _, _ = await classify(
        dict(
            kind="correct",
            target=1,
            scope=row["scope"],
            field=row["field"],
            basis=row["scope"],
            value="青色",
        ),
        {},
        text="改成青色",
        request=source_request,
        visible="灰色",
        catalog=[row],
    )
    assert result.kind == "none"


@pytest.mark.parametrize("scope,field", [("手账", "纸张"), ("名片", "底色")])
async def test_shared_field_or_scope_alone_does_not_authorize_existing_id(scope, field):
    row = dict(scope="手账", field="底色", value="紫色", state="observing")
    result, calls, _ = await classify(
        dict(kind="correct", scope=scope, field=field, value="青色", target=1),
        dict(use=[]),
        text="改成青色",
        request=scope + "选择" + field,
        visible="灰色",
        catalog=[row],
    )
    assert result.kind == "none" and len(calls) == 2
    assert "青色" not in str(calls[1]) and "紫色" not in str(calls[1])
