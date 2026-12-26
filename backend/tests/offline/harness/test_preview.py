"""The optional projection may only use evidence already in tool history."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from app.harness.strategies import Strategy, activate
from app.models.types import Message, MessageRole, ToolResult
from tests.eval.axis_context import CASES, build


async def project(setup, prompt, arm, history=None):
    history = history or setup.history
    messages = (*history, Message(role=MessageRole.USER, content=prompt))
    with activate(arm, query=prompt) as attempt:
        decision = await setup.context_manager.prepare(
            messages,
            provider="deepseek",
            model="deepseek-flash",
            max_output_tokens=2048,
            history_count=len(history),
        )
    return decision, attempt


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.case_id)
async def test_record_projection_and_controls(case, tmp_path):
    json.dumps(case.data)
    data = case.data
    assert len(data["source"]) < 20000
    rows = [row for row in data["source"].splitlines() if row.split()[0] == data["key"]]
    assert rows == [data["record"]]
    assert rows[0].split()[1] == "qty=" + data["expected"]
    original = build(case, None, tmp_path)
    candidate = build(case, None, tmp_path)
    before, base = await project(original, case.prompt, Strategy.BASELINE)
    after, arm = await project(candidate, case.prompt, Strategy.CONTEXT)
    assert before.tool_result_budget_tokens == after.tool_result_budget_tokens == 10080
    assert after.tool_result_tokens_after <= before.tool_result_tokens_after
    assert after.estimated_input_tokens <= before.estimated_input_tokens
    assert before.removed_tool_rounds == after.removed_tool_rounds == 0
    assert base.hits == 0
    assert original.history == candidate.history
    assert after.messages[3:-1] == original.history[3:]
    answer = SimpleNamespace(content=data["expected"], ok=True, tool_calls=[])
    assert candidate.judge(answer, []).correct
    if case.split == "control":
        assert before == after and not arm.hits
        assert not arm.observations and not base.observations
        assert original.judge(answer, []).correct
        return
    assert arm.hits == 1 and arm.observations == base.observations == {Strategy.CONTEXT}
    assert not original.judge(answer, []).correct
    assert original.judge(answer, []).signal and not candidate.judge(answer, []).signal
    raw = ToolResult.model_validate_json(after.messages[2].content)
    assert raw.output_truncated and raw.output_chars == len(data["source"])
    assert raw.tool_call_id == "past_0" and raw.output.splitlines().count(rows[0]) == 1
    assert (
        ToolResult.model_validate_json(original.history[2].content).output
        == data["source"]
    )
    answer.tool_calls = [
        SimpleNamespace(
            tool_call=original.history[1].tool_calls[0],
            result=ToolResult.model_validate_json(original.history[2].content),
        )
    ]
    assert original.judge(answer, []).correct
    assert original.judge(answer, []).metrics["rereads"] == 1


@pytest.mark.parametrize(
    "change",
    [
        "duplicate",
        "missing",
        "multi",
        "failed",
        "truncated",
        "receipt_id",
        "other",
        "bad_json",
        "long",
        "no_digits",
        "tail",
        "prefix",
        "malformed",
    ],
)
async def test_unusable_or_ambiguous_row_keeps_original_projection(tmp_path, change):
    case = CASES[0]
    setup = build(case, None, tmp_path)
    history = list(setup.history)
    payload = json.loads(history[2].content)
    prompt = case.prompt
    if change == "duplicate":
        payload["output"] += case.data["record"] + "\n"
    elif change == "missing":
        prompt = "请查 ZZ-87654"
    elif change == "multi":
        prompt += " 和 ZZ-87654"
    elif change == "failed":
        payload["success"] = False
    elif change == "truncated":
        payload["output_truncated"] = True
    elif change == "receipt_id":
        payload["tool_call_id"] = "missing"
    elif change == "other":
        history[2] = history[2].model_copy(update={"name": "other"})
    elif change == "long":
        payload["output"] = payload["output"].replace(
            case.data["record"], case.data["record"] + "x" * 700
        )
    elif change == "no_digits":
        prompt = "看看记录"
    elif change == "tail":
        prompt = payload["output"].splitlines()[-4].split()[0]
    elif change == "prefix":
        prompt = case.data["key"][:-1]
    elif change == "malformed":
        history[2] = history[2].model_copy(update={"tool_call_id": "mismatch"})
    encoded = json.dumps(payload, separators=(",", ":"))
    history[2] = history[2].model_copy(
        update={"content": encoded[:-1] if change == "bad_json" else encoded}
    )
    base, _ = await project(setup, prompt, Strategy.BASELINE, history)
    after, attempt = await project(setup, prompt, Strategy.CONTEXT, history)
    assert after == base and not attempt.hits and not attempt.observations


async def test_evidence_identity_survives_preview_and_other_strategies_are_unchanged(
    tmp_path,
):
    case = CASES[0]
    setup = build(case, None, tmp_path)
    source = case.data["source"]
    changes = dict(
        evidence_id="abcd" * 8,
        output_sha256=hashlib.sha256(source.encode()).hexdigest(),
        output_chars=len(source),
    )
    history = list(setup.history)
    history[2] = history[2].model_copy(
        update={"content": json.dumps(json.loads(history[2].content) | changes)}
    )
    base, _ = await project(setup, case.prompt, Strategy.BASELINE, history)
    other, _ = await project(setup, case.prompt, Strategy.TOOL, history)
    assert other == base
    after, attempt = await project(setup, case.prompt, Strategy.CONTEXT, history)
    assert attempt.hits == 1
    payload = json.loads(after.messages[2].content)
    assert all(payload[k] == v for k, v in changes.items())
