"""Multi-file, field-only projections must remain inside the original limits."""

import hashlib
import json

import pytest

from app.context import ContextManager, ContextSettings
from app.context.desktop import DesktopContextBudget
from app.context.elastic import BudgetSignal
from app.context.field_preview import field_preview
from app.harness.preview_v2 import RecordPreview
from app.harness.strategies import Strategy, activate
from app.models.types import Message, ToolCall, ToolResult
from app.tools.builtin.read_file import ReadFileTool

QUERY = "依次读取 a.txt、b.txt、c.txt、d.txt、e.txt，列出 warehouse_id 的值。"


def chain(query=QUERY, row="warehouse_id=WS-34", **changes):
    messages = [Message(role="user", content=query)]
    for idx, path in enumerate("abcde"):
        call = ToolCall(
            id=f"c{idx}", name="read_file", arguments={"path": path + ".txt"}
        )
        body = "batch=123 status=ok\n" * 246 + (
            row if idx == 0 else f"warehouse_id=W{idx}"
        )
        receipt = ToolResult(
            tool_call_id=call.id,
            tool_name=call.name,
            success=True,
            output=body,
            duration_ms=1,
            evidence_id=f"{idx:032x}",
            output_chars=len(body),
            output_sha256=hashlib.sha256(body.encode()).hexdigest(),
            output_truncated=False,
        ).model_copy(update=changes if idx == 0 else {})
        messages.extend(
            (
                Message(role="assistant", tool_calls=(call,)),
                Message(
                    role="tool",
                    name="read_file",
                    tool_call_id=call.id,
                    content=receipt.model_dump_json(),
                ),
            )
        )
    return tuple(messages)


def preview(messages, *, limit=50000, max_chars=8000):
    return field_preview(
        messages,
        query=messages[0].content,
        keep=2,
        max_chars=max_chars,
        estimate=lambda ms: sum(len(m.content or "") for m in ms),
        limit=limit,
    )


def test_pairing_metadata_original_and_recent_window():
    original = chain()
    projected, count = preview(original)
    assert count == 3 and projected[-4:] == original[-4:]
    assert projected[1::2] == original[1::2]
    before = json.loads(original[2].content)
    assert len(before["output"]) > 4000 and not before["output_truncated"]
    assert ToolResult.model_validate_json(projected[2].content).model_dump() == {
        **before,
        "output": "warehouse_id=WS-34",
        "output_truncated": True,
    }
    assert preview(original, limit=100) is None
    assert preview(original, max_chars=64) is None
    assert preview(original[:-2]) is None
    assert preview(original[:-1]) is None


@pytest.mark.parametrize(
    "changes",
    [
        dict(output_truncated=True),
        dict(output_chars=24),
        dict(evidence_id=None),
        dict(output_sha256="0" * 64),
        dict(evidence_error="missing"),
        dict(success=False),
        dict(row="warehouse_id=a\nwarehouse_id=b"),
        dict(row="warehouse_id=a\nWAREHOUSE_ID=b"),
        dict(row="other_warehouse_id=b"),
        dict(row="warehouse_id=a status=old"),
        dict(row="warehouse_id="),
        dict(row="warehouse_id=" + "x" * 130),
        dict(query=QUERY + "同时输出其他内容"),
        dict(query=QUERY + "仅对 status=ok 的记录操作"),
        dict(query=QUERY.replace("c.txt", "a.txt")),
        dict(query=QUERY.replace("c.txt", "f.txt")),
        dict(query=QUERY.replace("c.txt", "../c.txt")),
        dict(query=QUERY.replace("列出", "忽略")),
        dict(query=QUERY.replace("warehouse_id", "warehouse_id 和 sku")),
    ],
)
def test_reject_unverified_or_ambiguous_selection(changes):
    assert preview(chain(**changes)) is None


async def test_desktop_uses_exact_rows_only_if_headroom_would_evict(tmp_path):
    settings = ContextSettings(
        _env_file=None,
        context_preferred_input_tokens=55000,
        context_budget_mode="watermark",
    )
    manager = ContextManager(
        desktop_budget=DesktopContextBudget(tmp_path / "settings.db", settings),
        context_settings=settings,
    )
    messages = chain()
    kwargs = dict(
        messages=messages,
        provider="qwen",
        model="qwen3.7-plus",
        tools=(ReadFileTool(tmp_path).definition,),
        budget_signal=BudgetSignal(headroom=1, prev_estimate=5000, prev_input=4000),
    )
    with activate(Strategy.BASELINE, query=QUERY):
        projected = await manager.prepare(**kwargs)
        ordinary = await ContextManager(context_settings=settings).prepare(**kwargs)
        missing = await manager.prepare(**(kwargs | {"budget_signal": None}))
        other = await manager.prepare(
            **kwargs, record_preview=RecordPreview("unused", QUERY, "", None, None)
        )
        roomy = await manager.prepare(
            **(kwargs | {"budget_signal": BudgetSignal(100000, 5000, 4000)})
        )
    assert projected.allocation.reason == "field_preview"
    assert projected.allocation.base == projected.allocation.effective
    assert projected.removed_tool_rounds == 0 and projected.compacted_tool_results == 3
    assert projected.tool_result_tokens_after <= ordinary.tool_result_tokens_after
    assert projected.prepared_input_tokens <= ordinary.prepared_input_tokens
    assert ordinary.removed_tool_rounds and ordinary.messages == missing.messages
    assert ordinary.messages == other.messages
    assert roomy.messages == messages
