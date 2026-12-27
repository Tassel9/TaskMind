"""Counterfactuals for batch replacement without losing progress."""

import hashlib

import pytest

from app.agent.tool_round_executor import ToolRoundExecutor
from app.context import ContextManager, ContextSettings
from app.context.batch import batch_receipts
from app.context.blocks import MalformedToolBlock, partition_messages
from app.harness.strategies import Strategy, activate
from app.models.types import Message, MessageRole, ToolCall, ToolResult

QUESTION = "只汇总最后三份文件的结果"


def reads(n, query=QUESTION, *, bad=None):
    history = [Message(role=MessageRole.USER, content=query)]
    for i in range(n):
        name = "write_file" if bad == "write" and not i else "read_file"
        call = ToolCall(id=f"id-{i}", name=name, arguments={"path": f"x{i}.txt"})
        text = "".join(
            f"entry{j:03},zone={j + 100},count={j + 1001}\n" for j in range(102)
        )
        result = ToolResult(
            tool_name=name,
            tool_call_id=call.id,
            success=True,
            duration_ms=1,
            output=text,
            output_chars=len(text),
            output_sha256=hashlib.sha256(text.encode()).hexdigest(),
            evidence_id=f"{i:032x}",
        )
        if i == 0 and bad == "unverified":
            result = result.model_copy(update={"evidence_id": None})
        history.extend(
            [
                Message(role=MessageRole.ASSISTANT, tool_calls=(call,)),
                ToolRoundExecutor._result_message(result),
            ]
        )
    return tuple(history)


def extra(seq, *, target=3, query=QUESTION):
    return batch_receipts(
        seq,
        query=query,
        target=target,
        keep=2,
        estimate=lambda ms: sum("已成功读取" not in m.content for m in ms),
    )


def test_batch_preserves_recent_evidence_and_whole_rounds():
    seq = reads(5)
    updated, count = extra(seq)
    assert count == 2
    assert updated[-6:] == seq[-6:]
    assert updated[1::2] == seq[1::2]
    for i in (2, 4):
        receipt = ToolResult.model_validate_json(updated[i].content)
        original = ToolResult.model_validate_json(seq[i].content)
        assert receipt.output_truncated and receipt.evidence_id == original.evidence_id
        assert receipt.output_sha256 == original.output_sha256
        assert original.output not in receipt.output
    assert not any(
        isinstance(b, MalformedToolBlock) for b in partition_messages(updated)
    )
    assert not extra(seq, target=2)
    assert not extra(seq, target=5)


@pytest.mark.parametrize("bad", ["write", "unverified"])
def test_batch_never_extra_evicts_irreplaceable_data(bad):
    assert extra(reads(5, bad=bad)) is None


@pytest.mark.parametrize(
    "query",
    [
        "汇总所有文件",
        "比较第一份和最后三份",
        "列出最近四份结果",
        "只汇总最后三份并保留 x0.txt",
        "保留 SKU-001 及最后三份",
        "最后三份和最后五份",
        "the last 4 files",
        "last 0 files",
    ],
)
def test_dependency_or_uncertainty_falls_back(query):
    assert not extra(reads(5, query), query=query)


@pytest.mark.parametrize("issue", ["duplicate", "failed", "partial", "named"])
def test_distinct_recent_reads_and_named_basenames(issue):
    query = QUESTION + ("，再列出 X0.txt 的校验码" if issue == "named" else "")
    seq = list(reads(5, query))
    for i in range(5):
        name = f"data/x{i}.txt"
        if i == 4 and issue == "duplicate":
            name = ".\\DATA\\x3.txt"
        call = (
            seq[2 * i + 1]
            .tool_calls[0]
            .model_copy(update={"arguments": {"path": name}})
        )
        seq[2 * i + 1] = seq[2 * i + 1].model_copy(update={"tool_calls": (call,)})
    if issue in ("failed", "partial"):
        patch = {"success": False} if issue == "failed" else {"output_truncated": True}
        result = ToolResult.model_validate_json(seq[-1].content).model_copy(
            update=patch
        )
        seq[-1] = ToolRoundExecutor._result_message(result)
    assert extra(tuple(seq), query=query) is None


async def test_pressure_and_runtime_guard():
    async def project(seq, enabled, query):
        manager = ContextManager(
            context_settings=ContextSettings(
                _env_file=None,
                context_tool_batch_enabled=enabled,
            )
        )
        with activate(Strategy.BASELINE, query=query):
            return await manager.prepare(
                seq,
                model="deepseek-flash",
                provider="deepseek",
                max_output_tokens=2000,
            )

    short = reads(3)
    assert await project(short, True, QUESTION) == await project(short, False, QUESTION)
    seq = reads(7)
    old = await project(seq, False, QUESTION)
    new = await project(seq, True, QUESTION)
    assert not old.batch_applied
    assert new.batch_applied
    assert old.removed_tool_rounds > 0 and new.removed_tool_rounds == 0
    assert new.compacted_tool_results > 0
    assert new.messages[-6:] == seq[-6:]
    assert new.tool_result_tokens_after <= 0.65 * new.tool_result_budget_tokens
    assert await project(seq, True, "") == old
