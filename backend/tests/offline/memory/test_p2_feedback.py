"""Source-grounded P2 attribution. Fixed model output, no network."""

import json

import pytest
from pydantic import ValidationError

from app.memory.preferences import feedback, signals
from app.memory.preferences.diagnostics import capture
from tests.offline.agent.test_agent_runtime import fake_registry, model_response
from tests.offline.memory.test_preference_turn import chat, hints  # noqa: F401

REQUEST = "我的封面要选图案，有条纹和圆点，条件相同。帮我选一个。"
PICK = dict(
    kind="choose",
    scope="封面",
    field="图案",
    value="圆点",
    options=["条纹", "圆点"],
    selected=2,
)
FIX = dict(kind="correct", scope="封面", field="图案", value="圆点")


async def classify(
    *answers,
    current="改用圆点。",
    previous=REQUEST,
    visible="条纹",
    catalog=(),
    p2=True,
):
    registry, adapter = fake_registry(
        [
            model_response(
                content=v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            )
            for v in answers
        ]
    )
    try:
        with capture() as events:
            fn = feedback.analyze if p2 else signals.analyze
            result = await fn(
                registry, "fake", None, current, previous, visible, catalog
            )
        calls = [json.loads(r.messages[-1].content) for r in adapter.requests]
        assert len(calls) <= 2
        return result, calls, [event["reason"] for event in events]
    finally:
        await registry.close()


@pytest.mark.parametrize(
    "current", ["改用圆点。", "我还是想换成圆点。", "请改为圆点，只回选项名。"]
)
@pytest.mark.parametrize("previous", [REQUEST, "请给我的封面挑一种图案，圆点或条纹。"])
async def test_free_choice_misattribution_uses_actual_response(current, previous):
    old, calls, before = await classify(
        PICK, current=current, previous=previous, p2=False
    )
    new, after, log = await classify(PICK, current=current, previous=previous)
    assert old.kind == "none" and "choice_mismatch" in before and calls == after
    assert (new.kind, new.scope, new.field, new.value, new.quote) == (
        "correct",
        "封面",
        "图案",
        "圆点",
        current,
    )
    assert new.options == [] and new.selected == 0
    assert "assistant_choice" in log and "verified" in log
    assert signals.grounded(new, current, "条纹", influenced=False)


async def test_recover_missing_labels_for_grounded_free_switch_without_sending_choice():
    for current, visible in [("改用圆点。", "条纹"), ("改用条纹。", "圆点")]:
        new, calls, log = await classify(
            {"kind": "none"},
            dict(category="封面", field="图案"),
            current=current,
            visible=visible,
        )
        assert new.kind == "correct" and new.value == current[2:-1]
        assert "assistant_choice" in log and "recover_labels" in log
        assert calls[1] == {"request": REQUEST, "field": "", "catalog": []}


async def test_supplied_options_are_not_misread_as_assistant_selected_options():
    response, calls, _ = await classify(
        PICK, dict(category="封面"), visible="条纹\n圆点"
    )
    assert response.kind == "choose" and len(calls) == 2


@pytest.mark.parametrize(
    ("previous", "current", "visible"),
    [
        (REQUEST, "改用圆点。", "条纹\n材料未知"),
        (REQUEST, "改用圆点。", "**圆点**"),
        (REQUEST, "第二个", "条纹"),
        (REQUEST, "换成圆点或其他图案", "条纹"),
        (REQUEST, "不要改用圆点。", "条纹"),
        (REQUEST, "圆点也行", "条纹"),
        (REQUEST, "只是这次改用圆点", "条纹"),
        (REQUEST, "改用圆点。", ""),
        (REQUEST, "改用圆点。", "别用条纹"),
        ("封面要选图案，帮我选。", "改用圆点。", "条纹"),
        ("封面有条纹或圆点，帮我选，必须选条纹。", "改用圆点。", "条纹"),
        ("帮我选条纹或圆点，条纹缺货。", "改用圆点。", "条纹"),
        ("给我列出条纹和圆点供我选", "改用圆点。", "条纹"),
        ("给朋友挑图案，帮我选，条纹或圆点。", "改用圆点。", "条纹"),
        ("帮我选条纹或圆点并下单。", "改用圆点。", "条纹"),
        ("只有条纹或圆点。", "改用圆点。", "条纹"),
    ],
)
async def test_reclassification_requires_a_specific_substitution(
    previous, current, visible
):
    resp, _, log = await classify(
        PICK, previous=previous, current=current, visible=visible
    )
    assert resp.kind == "none" and "assistant_choice" not in log


@pytest.mark.parametrize(
    "change",
    [
        {"selected": 1},
        {"quote": "另一句话"},
        {"target": 5},
        {"value": "条纹"},
        {"scope": "周末封面条纹"},
    ],
)
async def test_repair_cannot_override_disputed_identity_or_selection(change):
    resp, _, _ = await classify(PICK | change)
    assert resp.kind == "none"


async def test_protocol_error_is_not_a_host_vote():
    with pytest.raises(ValidationError):
        await classify(json.dumps(PICK) + " invalid")


async def test_delegation_before_options_is_not_a_preselected_value():
    new, _, _ = await classify(
        PICK, previous="我的封面要定图案，帮我选条纹还是圆点，必须只回选项名。"
    )
    assert new.kind == "correct"


async def test_an_explicit_correction_with_a_verb_keeps_the_grounded_value():
    new, _, _ = await classify(FIX | {"value": "改用圆点"})
    assert new.kind == "correct" and new.value == "圆点"


async def test_native_correction_preserves_a_valid_reordered_scope():
    original = FIX | {"scope": "封面绘制", "quote": "改用圆点。"}
    result, calls, _ = await classify(
        original, previous="我绘制的封面要选图案，有条纹和圆点。帮我选一个。"
    )
    assert len(calls) == 1
    assert (result.kind, result.scope, result.field) == ("correct", "封面绘制", "图案")


@pytest.mark.parametrize(
    "previous", ["封面图案有细条纹或圆点，帮我选。", "封面图案有条纹或圆点线，帮我选。"]
)
async def test_a_fragment_of_an_option_is_not_an_alternative(previous):
    new, _, _ = await classify(PICK, previous=previous)
    assert new.kind == "none"


async def test_recovery_cannot_learn_an_option_as_an_attribute():
    result, _, _ = await classify({"kind": "none"}, dict(category="封面", field="条纹"))
    assert result.kind == "none"


async def test_alternative_value_is_matched_to_the_existing_field():
    row = dict(
        id="i",
        scope="封面",
        field="图案",
        state="observing",
        value="圆点",
        source="inferred",
    )
    result, _, _ = await classify(PICK, catalog=[row])
    assert (result.kind, result.target, result.value) == ("correct", 1, "圆点")


async def test_a_known_opposite_value_still_needs_equivalence_check():
    row = dict(
        id="i",
        scope="封面",
        field="图案",
        state="active",
        value="条纹",
        source="inferred",
    )
    result, calls, _ = await classify(PICK, {"use": []}, catalog=[row])
    assert len(calls) == 2 and result.target == 1 and not result.same_as_target
    assert result.kind == "correct" and result.value == "圆点"


async def test_compound_request_only_classifies_the_prior_edit():
    current = "把这张改成圆点，顺便起草一份邀请函。"
    result, calls, log = await classify(FIX, current=current)
    assert calls[0]["current"] == result.quote == "把这张改成圆点"
    assert "separate_edit" in log and result.kind == "correct"
    assert signals.grounded(result, current, "条纹", influenced=False)


@pytest.mark.parametrize(
    ("previous", "visible", "text", "reason"),
    [
        (REQUEST, "圆点", "改用圆点", "repeated_instruction"),
        (REQUEST, "我推荐选择圆点。", "改用圆点", "repeated_instruction"),
        (REQUEST, "条纹", "改用圆点", None),
        ("我选圆点，请照做", "条纹", "改用圆点", "instruction_repeated"),
        ("我已经定好条纹，请照做", "条纹", "改用圆点", "requested_revision"),
        ("这次从条纹和圆点里选", "条纹", "改用圆点", "temporary"),
        (REQUEST, "条纹", "只限这回改用圆点", "temporary"),
        ("我想下单", "条纹", "改用圆点", "no_free_decision"),
        (REQUEST, "", "改用圆点", "unverified_parent"),
        (REQUEST, "条纹", "改成纯色，顺便写一份圆点介绍", "unbound_correction"),
    ],
)
def test_observation_is_a_veto_for_unbound_or_original_directions(
    previous, visible, text, reason
):
    assert feedback.observation(previous, visible, text, "圆点") == reason


FRAME = dict(audience="self", object="封面", purpose="", conditions=[])
USE = dict(audience="self", function="ordinary", purpose="")
MATCH = dict(audience="self", mode="recommend", checks=[dict(n=1, relation="open")])


@pytest.fixture
async def host(chat):  # noqa: F811
    ctx, send, adapter = chat
    service = ctx.application.preferences
    service.store.v5 = True
    service.p2 = True

    async def turn(prompt, answer, *analyses, reply=None):
        for a in analyses:
            adapter.responses.append(model_response(content=json.dumps(a)))
        kwargs = (
            dict(cid=reply["conversation_id"], previous=reply["preference_result_id"])
            if reply
            else {}
        )
        row = await send(prompt, answer, **kwargs)
        blob = await ctx.application.conversation_store.preference_lineage(
            service.store.partition, row["result"].run_id
        )
        if blob:
            row["work"] = service.store.open_lineage(blob)
        return row

    return service.store, turn


async def test_rpc_two_real_switches_then_reminder_then_conflict(host):
    store, turn = host
    for n, text in enumerate(["改用圆点。", "我还是想换成圆点。"], 1):
        initial = await turn(REQUEST, "条纹")
        revision = await turn(text, "圆点", PICK, FRAME, reply=initial)
        assert revision["work"]["origin"] == "correction"
        state = await store.snapshot()
        (item,) = state["items"]
        assert item["support"] == item["corrections"] == len(item["situations"]) == n
        assert item["state"] == ("active" if n == 2 else "observing")
    active = await store.change("auto_on", state["revision"])
    initial = await turn(REQUEST, "条纹", USE, MATCH)
    assert hints(initial)
    reminder = await turn("改用圆点。", "圆点", PICK, reply=initial)
    assert reminder["work"]["origin"] == "execution_reminder"
    assert await store.snapshot() == active
    initial = await turn(REQUEST, "圆点", USE, MATCH)
    await turn(
        "改用条纹。",
        "条纹",
        PICK | dict(value="条纹", selected=1),
        dict(use=[]),
        FRAME,
        reply=initial,
    )
    (item,) = (await store.snapshot())["items"]
    assert item["state"] == "paused" and item["support"] == 1


async def test_rpc_explicit_request_and_temporary_substitution_do_not_vote(host):
    store, turn = host
    first = await turn("请给我的封面按已定图案画，我已选条纹。", "条纹")
    changed = await turn("改用圆点。", "圆点", FIX, reply=first)
    assert changed["work"]["origin"] == "requested_revision"
    first = await turn(REQUEST, "条纹")
    await turn("这次改用圆点。", "圆点", reply=first)
    assert not (await store.snapshot())["items"]


async def test_rpc_compound_edit_and_new_work_do_not_share_a_vote(host):
    store, turn = host
    first = await turn(REQUEST, "条纹")
    message = "上一张改成圆点，顺便起草一份邀请函。"
    result = await turn(message, "圆点\n欢迎来访！", FIX, FRAME, reply=first)
    assert result["work"]["parent"] == first["work"]["result"]
    assert message in [m.content for m in result["requests"][-1].messages]
    assert all(
        "邀请函" not in json.loads(req.messages[-1].content).get("current", "")
        for req in result["requests"][:-1]
    )
    (item,) = (await store.snapshot())["items"]
    assert (item["field"], item["scope"], item["support"]) == ("图案", "封面", 1)


@pytest.mark.parametrize(
    "phrase", ["请把图案换为圆点。", "这项改为圆点吧。", "把上面的选项换成圆点。"]
)
async def test_a_deictic_subject_can_refer_to_the_one_decision(phrase):
    p, _, _ = await classify(PICK, current=phrase)
    assert (p.kind, p.value) == ("correct", "圆点")


@pytest.mark.parametrize(
    "phrase", ["请把另一个人的衣服换为圆点。", "不要改用圆点。", "如果换成圆点呢？"]
)
async def test_unrelated_or_negated_subject_is_not_repaired(phrase):
    p, _, _ = await classify(PICK, current=phrase)
    assert p.kind == "none"


async def test_fill_empty_value_only_from_a_unique_visible_literal():
    visible = "条纹\n圆点"
    p, _, _ = await classify(
        PICK | {"value": ""}, dict(category="封面"), visible=visible, current="我选圆点"
    )
    assert (p.kind, p.value) == ("choose", "圆点")
    for invalid in ("都行", "不选圆点", "条纹和圆点"):
        p, _, _ = await classify(PICK | {"value": ""}, visible=visible, current=invalid)
        assert p.kind == "none"


async def test_p2_opt_out_cannot_forget_context_and_keep_the_votes(chat):  # noqa: F811
    ctx, send, _ = chat
    store = ctx.application.preference_store
    store.v5 = True
    for i in range(2):
        state = await store.snapshot()
        await store.observe(
            expected_revision=state["revision"],
            input_id=f"i{i}",
            conversation_id=f"c{i}",
            task_id=f"t{i}",
            scope="封面",
            field="图案",
            value="圆点",
            kind="correct",
            situation=FRAME,
        )
    await store.change("auto_on", (await store.snapshot())["revision"])
    assert not ctx.application.preferences.p2
    assert not hints(await send(REQUEST, "条纹"))


@pytest.mark.parametrize("wording", ["已指定", "已经选定", "刚刚决定用"])
async def test_habitual_activity_does_not_make_a_fixed_value_permanent(
    host,
    wording,  # noqa: F811
):
    store, turn = host
    text = f"我平时写的笔记本封面，图案{wording}圆点。"
    declared = dict(
        kind="declare", scope="封面", field="图案", value="圆点", quote="圆点"
    )
    r = await turn(text, "圆点", declared)
    assert r["work"]["origin"] == "current_requirement"
    assert not (await store.snapshot())["items"]
    future = f"以后{text}"
    await turn(future, "好的", declared, FRAME)
    (item,) = (await store.snapshot())["items"]
    assert item["source"] == "declared" and item["value"] == "圆点"
