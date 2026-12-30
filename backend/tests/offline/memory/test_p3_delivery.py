"""v5 P3. Fixed answers, RPC + real stores and loop, no live adapters."""

import json
from uuid import uuid4

import pytest

from app.memory.preferences.delivery import Check, contract, options, reminder
from app.models.types import ModelUsage, ToolCall
from app.server.rpc.methods.conversations import conversation_send
from tests.offline.agent.test_agent_runtime import model_response
from tests.offline.memory.test_p2_feedback import MATCH, USE
from tests.offline.memory.test_p2_situations import seed
from tests.offline.memory.test_preference_turn import chat  # noqa: F401

PROMPT = "我个人阅读的背景配色，有浅色和深色，帮我选一个，只回选项名。"
ARRAY = "我的阅读配色可选浅色或深色。请帮我决定，只返回含一个名称的JSON数组。"
VOLUME = "我自己做饭时量了700毫升液体，帮我换算成合适的单位，只写数字和单位。"
ALL = Check("pass", "pass", "pass")
ROW = dict(scope="个人阅读", field="配色", value="深色")


@pytest.mark.parametrize(
    "lead",
    [
        "有深色和浅色，帮我选一个",
        "请在浅色与深色里帮我挑一个",
        "请从深色、浅色、白色中选一种",
        "可选浅色或深色，替我决定",
        "候选为白色/深色，帮我挑一种",
        "我个人在浅色和深色之间选，帮我推荐",
    ],
)
def test_delegated_choice(lead):
    spec = contract(lead + "，只写名称。", ROW)
    assert spec and spec.assess("深色") == ALL
    assert spec.assess(
        spec.choices[0] if spec.choices[0] != "深色" else spec.choices[1]
    ) == Check("pass", "fail", "pass")
    assert spec.assess("浅色、深色") == Check()
    assert spec.assess("深色很好") == Check()
    assert spec.assess("**深色**") == Check("pass", "pass", "fail")


@pytest.mark.parametrize(
    "bad",
    [
        "这次用浅色",
        "只能选浅色",
        "已选浅色",
        "不选深色",
        "请发送给对方",
        "帮别人挑",
        "如果缺货就算了",
        "顺便做一个表",
        "只剩一个选项",
        "请下单",
        "更便宜的优先",
        "再从大和小中挑一个",
        "我就选浅色",
        "用药",
        "不要参考历史",
        "我决定用浅色",
    ],
)
def test_no_repair_on_exceptions_or_constrained_tasks(bad):
    assert contract(PROMPT + bad, ROW) is None


def test_abstain_on_subjective_or_unconstrained_output():
    assert contract("个人阅读的界面要温馨一点。", ROW) is None
    assert contract("我有浅色和深色，帮我选一种。", ROW) is None
    assert contract("有灰和白，帮我挑一种，只回复名称。", ROW) is None
    assert options("有" + "和" * 420 + "。") == ()


@pytest.mark.parametrize(
    "answer,expected",
    [
        ('["深色"]', ALL),
        ('["浅色"]', Check("pass", "fail", "pass")),
        ("深色", Check("pass", "pass", "fail")),
        ('```json\n["深色"]\n```', Check("pass", "pass", "fail")),
        ('["深色","浅色"]', Check()),
        ('["深色"] 请确认', Check()),
        ('{"name":"深色"}', Check()),
        ("我选深色，不要浅色", Check()),
    ],
)
def test_array(answer, expected):
    rule = contract(ARRAY, ROW)
    assert rule.assess(answer) == expected
    if rule.formatting_only(expected):
        assert rule.assess(rule.render()) == ALL


@pytest.mark.parametrize(
    "value",
    [
        "改用深色。",
        "请换成深色，只回选项名。",
        "改成深色吧",
        "请改用深色，只输出含一个选项名的 JSON 数组。",
    ],
)
def test_specific_execution_reminder(value):
    assert reminder(value, "深色")


@pytest.mark.parametrize(
    "value",
    [
        "改用浅色",
        "不要改用深色",
        "这次改用深色",
        "以后改用深色",
        "改成深色，顺便做张海报",
        "我喜欢深色",
        "改成深色还是浅色？",
    ],
)
def test_correction_cannot_mask_a_control_or_other_decision(value):
    assert not reminder(value, "深色")


def test_f09_order_and_format_are_independent():
    spec = contract(
        "我有棉布、羊毛、亚麻，帮我排一下，每项一行，不加编号。",
        dict(scope="面料展示", field="顺序", value="羊毛、亚麻、棉布"),
    )
    assert spec.assess("1. 羊毛\n2. 亚麻\n3. 棉布") == Check("pass", "pass", "fail")
    assert spec.assess("亚麻\n棉布\n羊毛") == Check("pass", "fail", "pass")
    assert spec.assess("亚麻\n羊毛") == Check("fail", "unknown", "pass")
    assert spec.assess("棉布\n羊毛\n❤") == Check()
    assert spec.assess(spec.render()) == ALL
    assert contract("我的散文是否需要一个爱心符号？", ROW) is None


@pytest.mark.parametrize(
    "answer,expected",
    [
        ("700毫升", Check("pass", "fail", "pass")),
        ("700升", Check("fail", "pass", "pass")),
        ("0.7升", ALL),
        ("0.70 升", ALL),
        ("七百毫升", Check()),
        ("0.7升，700毫升", Check()),
        ("0.7米", Check("fail", "fail", "pass")),
        ("大约0.7升", Check()),
    ],
)
def test_f03_quantity_is_distinct_from_unit(answer, expected):
    rule = contract(VOLUME, dict(scope="厨房计量", field="单位", value="升"))
    assert rule.assess(answer) == expected


def test_precision_and_nonconvertible_values():
    row = dict(scope="计量", field="单位", value="升")
    rule = contract(VOLUME + "保留两位小数。", row)
    assert rule.assess("0.70升") == ALL
    assert rule.assess("0.7升") == Check("pass", "pass", "fail")
    for ambiguous in [
        "2克",
        "1.3升和8毫升",
        "约700毫升",
        "5升到8升",
        "-5升",
        "1/3升",
        "2万升",
    ]:
        assert contract(VOLUME.replace("700毫升", ambiguous), row) is None
    assert contract(VOLUME.replace("700", "701") + "保留一位小数。", row) is None
    assert contract(VOLUME + "请用毫升。", row) is None


@pytest.fixture
async def live(chat):  # noqa: F811
    ctx, _, adapter = chat
    app = ctx.application
    prefs = app.preferences
    prefs.store.v5 = prefs.p2 = prefs.p3 = True
    runtime = app.conversation_service._run_manager._runtime

    async def turn(text, *answers, reply=None, analyses=None):
        if analyses is None:
            analyses = () if reply else (USE, MATCH)
        for a in analyses:
            adapter.responses.append(model_response(content=json.dumps(a)))
        for a in answers:
            if isinstance(a, str):
                a = model_response(
                    content=a,
                    usage=ModelUsage(input_tokens=50, output_tokens=5, model_calls=1),
                )
            adapter.responses.append(a)
        cid = (
            reply["conversation_id"]
            if reply
            else (await app.conversation_store.create(title="p3")).id
        )
        params = dict(conversation_id=cid, input_id=uuid4().hex, content=text)
        if reply:
            params["reply_to_result_id"] = reply["preference_result_id"]
        start = len(adapter.requests)
        data = await conversation_send(params, ctx)
        blob = await app.conversation_store.preference_lineage(
            prefs.store.partition, data["result"].run_id
        )
        data["ledger"] = prefs.store.open_lineage(blob) if blob else {}
        data["req"] = adapter.requests[start:]
        assert not any(
            m.name in ("taskmind_delivery_check", "taskmind_preference")
            for m in data["result"].messages
        )
        assert not adapter.responses
        return data

    return prefs, runtime, turn, adapter


async def test_repair_is_private_budgeted_and_not_a_vote(live):
    prefs, runtime, turn, _ = live
    state = await seed(prefs.store)
    r = await turn(PROMPT, "浅色", "深色")
    assert r["content"] == "深色"
    assert "浅色" not in [m.content for m in r["result"].messages]
    assert not r["req"][-1].tools
    assert r["req"][-1].messages[-1].name == "taskmind_delivery_check"
    assert r["result"].steps == 2
    assert r["result"].usage.input_tokens == 100
    w = r["ledger"]
    assert w["delivery"]["first"]["direction"] == "fail"
    assert w["delivery"]["final"]["direction"] == "pass"
    assert w["delivery"]["action"] == "repaired"
    assert w["attempts"][1]["refs"] == w["attempts"][0]["refs"] == w["refs"]
    assert w["saved"] and w["displayed"] is None
    assert "深色" not in json.dumps(w, ensure_ascii=False)
    assert await prefs.store.snapshot() == state


async def test_f03_retry_cannot_corrupt_quantity_and_reminders_cannot_vote(live):
    prefs, _, turn, _ = live
    state = await seed(prefs.store, scope="厨房计量", field="单位", value="升")
    original = await turn(VOLUME, "700毫升", "700升")
    assert original["content"] == "700毫升"
    checks = original["ledger"]["delivery"]
    assert checks["retry"]["task"] == "fail"
    assert checks["action"] == "retry_rejected"
    assert checks["first"] == checks["final"]
    for answer in ("700毫升", "0.7升"):
        original = await turn("请改用升。", answer, reply=original)
        assert original["ledger"]["origin"] == "execution_reminder"
        assert len(original["req"]) == 1
        assert await prefs.store.snapshot() == state
    ok = await turn(VOLUME, "700毫升", "0.7升")
    assert ok["content"] == "0.7升"


@pytest.mark.parametrize(
    "text,answer,expected,action",
    [
        (PROMPT, "深色", "深色", "pass"),
        (PROMPT, "**深色**", "深色", "format"),
        (ARRAY, "深色", '["深色"]', "format"),
        (PROMPT, "我觉得需要加点活力", "我觉得需要加点活力", "abstain"),
    ],
)
async def test_no_call_for_success_structural_edits_or_unknown(
    live, text, answer, expected, action
):
    prefs, _, turn, _ = live
    await seed(prefs.store)
    r = await turn(text, answer)
    assert r["content"] == expected
    assert len(r["req"]) == 3
    assert r["ledger"]["delivery"]["action"] == action


@pytest.mark.parametrize("limit", ["step", "call", "unknown", "warning"])
async def test_skip_if_no_headroom(live, limit):
    prefs, runtime, turn, _ = live
    await seed(prefs.store)
    first = "浅色"
    if limit == "step":
        runtime._loop._max_steps = 1
    if limit == "call":
        runtime._run_budget.config.hard_model_calls = 1
    if limit == "unknown":
        first = model_response(content=first)
    if limit == "warning":
        runtime._run_budget.config.warning_model_calls = 1
    r = await turn(PROMPT, first)
    assert r["content"] == "浅色"
    assert r["ledger"]["delivery"]["action"] == "budget_skip"


async def test_retry_tool_is_discarded(live):
    prefs, _, turn, _ = live
    await seed(prefs.store)
    tool = ToolCall(id="x", name="counter", arguments={})
    r = await turn(PROMPT, "浅色", model_response(tool_calls=(tool,)))
    assert r["content"] == "浅色" and not r["result"].tool_calls
    assert r["ledger"]["delivery"]["action"] == "invalid_retry"


async def test_p2_can_still_run_without_verification(live):
    prefs, _, turn, _ = live
    prefs.p3 = False
    await seed(prefs.store)
    r = await turn(PROMPT, "浅色")
    assert r["content"] == "浅色" and "delivery" not in r["ledger"]


async def test_change_during_review_discards_both_drafts(live, monkeypatch):
    prefs, _, turn, adapter = live
    state = await seed(prefs.store)
    orig = adapter.complete

    async def cancel(request):
        rsp = await orig(request)
        if request.messages[-1].name == "taskmind_delivery_check":
            await prefs.store.change("auto_off", state["revision"])
        return rsp

    monkeypatch.setattr(adapter, "complete", cancel)
    r = await turn(PROMPT, "浅色", "深色")
    assert not r["result"].ok
    assert r["content"] not in ("浅色", "深色")


@pytest.mark.parametrize(
    "suffix", ["我想要浅色。", "还是浅色吧。", "用前者，选第一个。", "我更喜欢浅色。"]
)
def test_express_override_survives_even_if_the_matcher_was_wrong(suffix):
    assert contract(PROMPT + suffix, ROW) is None


async def test_transport_failure_keeps_original_without_a_second_retry(
    live, monkeypatch
):
    prefs, _, turn, adapter = live
    state = await seed(prefs.store)
    orig = adapter.complete

    async def fail(request):
        response = await orig(request)
        if request.messages[-1].name == "taskmind_delivery_check":
            raise TimeoutError("failed revision")
        return response

    monkeypatch.setattr(adapter, "complete", fail)
    r = await turn(PROMPT, "浅色", "unused")
    assert r["content"] == "浅色"
    assert r["ledger"]["delivery"]["action"] == "retry_error"
    assert len(r["req"]) == 4
    assert await prefs.store.snapshot() == state


async def test_neutral_or_unbound_request_cannot_force_a_retry(live):
    prefs, _, turn, _ = live
    state = await seed(prefs.store)
    r = await turn(
        PROMPT,
        "浅色",
        analyses=[dict(audience="other", function="ordinary", purpose="")],
    )
    assert not r["ledger"].get("delivery")
    assert not r["preference_decision"]["used"]
    assert await prefs.store.snapshot() == state


async def test_real_early_choice_is_not_repaired_during_training(live):
    prefs, _, turn, _ = live
    r = await turn(PROMPT, "浅色", analyses=[])
    assert len(r["req"]) == 1
    assert not r["ledger"].get("delivery")
    assert (await prefs.store.snapshot())["items"] == []


async def test_only_encrypted_outcomes_survive_and_can_be_deleted(live):
    from app.conversation.store import SQLiteConversationStore

    prefs, _, turn, _ = live
    await seed(prefs.store)
    r = await turn(PROMPT, "浅色", "深色")
    chats = SQLiteConversationStore(prefs.store.database)
    params = (prefs.store.partition, r["result"].run_id)
    blob = await chats.preference_lineage(*params)
    assert blob and b"repaired" not in blob
    assert r["ledger"]["delivery"]["action"] == "repaired"
    assert await chats.delete(r["conversation_id"])
    assert not await chats.preference_lineage(*params)
