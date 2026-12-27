"""Offline guardrails for source-bound previews, eviction and explicit retrieval."""

import json
from types import SimpleNamespace

import pytest

from app.agent.events import InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.agent.tool_round_executor import ToolRoundExecutor
from app.context import (
    ContextManager,
    ContextSettings,
    ConversationReducer,
    MalformedToolBlock,
    partition_messages,
)
from app.evidence import EvidenceRecorder, SQLiteEvidenceStore, register_evidence_tools
from app.harness.preview_v2 import (
    REFERENCE_NAME,
    _standalone_row,
    bind_preview,
    requested_call_id,
    requested_record,
)
from app.harness.strategies import Strategy, configured
from app.models.types import Message, MessageRole, ToolCall, ToolResult
from app.tools import ToolExecutionContext, ToolExecutor, ToolRegistry
from app.tools.builtin.read_file import ReadFileTool
from app.tools.catalog import ensure_tool_search_registered
from tests.eval.axis_context import _history, _make
from tests.offline.agent.test_agent_runtime import fake_registry, model_response
from tests.offline.context.test_context_summary import FakeSummarizer

CONV = "ledger"
V2 = Strategy.CONTEXT_V2


async def fixture(tmp_path, *, size=710, position=265):
    case = _make("dev", 1, "SKU", "stock.txt", position, 123, size=size)
    data = case.data
    files = {"stock.txt": data["source"], **data["aux"]}
    tools = ToolRegistry()
    tools.register(ReadFileTool(tmp_path))
    store = SQLiteEvidenceStore(tmp_path / "case.db")
    await store.initialize()
    register_evidence_tools(tools, store)
    ensure_tool_search_registered(tools)
    executor = ToolExecutor(tools, output_recorder=EvidenceRecorder(store))
    history = list(_history(files))
    for i, (name, text) in enumerate(files.items()):
        (tmp_path / name).write_text(text, encoding="utf8", newline="")
        call = history[1 + i * 2].tool_calls[0]
        result = await executor.execute(
            call,
            context=ToolExecutionContext(
                tool_call=call, run_id="first", conversation_id=CONV
            ),
        )
        assert result.success and result.evidence_id
        history[2 + i * 2] = ToolRoundExecutor._result_message(result)
    return SimpleNamespace(
        history=history,
        tools=tools,
        store=store,
        query=case.prompt,
        data=data,
        receipt=ToolResult.model_validate_json(history[2].content),
    )


async def bind(f, **kwargs):
    options = dict(
        registry=f.tools,
        conversation_id=CONV,
        available={"read_file", "tool_search"},
        allowed=None,
    )
    return await bind_preview(f.history, f.query, **(options | kwargs))


async def run(f, strategy, *, turns=0):
    for i in range(turns):
        f.history.extend(
            (
                Message(role=MessageRole.USER, content=f"事项 {i}"),
                Message(role=MessageRole.ASSISTANT, content="已记录"),
            )
        )
    original = tuple(m.model_dump_json() for m in f.history)
    search = ToolCall(
        id="s", name="tool_search", arguments={"query": "evidence_search evidence_read"}
    )
    lookup = ToolCall(
        id="q",
        name="evidence_search",
        arguments={"query": f.data["key"], "tool_name": "read_file"},
    )
    registry, adapter = fake_registry(
        [
            model_response(tool_calls=(search,)),
            model_response(tool_calls=(lookup,)),
            model_response(content="offline"),
        ]
    )
    adapter.config = adapter.config.model_copy(
        update={"provider": "deepseek", "model": "deepseek-flash"}
    )
    events = InMemoryEventHandler()
    manager = ContextManager(
        context_settings=ContextSettings(_env_file=None),
        conversation_reducer=ConversationReducer(FakeSummarizer()),
    )
    agent = AgentRuntime(
        registry,
        f.tools,
        provider="fake",
        max_output_tokens=2048,
        adaptive_strategy=strategy,
        context_manager=manager,
        tool_output_recorder=EvidenceRecorder(f.store),
    )
    result = await agent.run(
        f.query, history=f.history, conversation_id=CONV, event_handler=events
    )
    assert result.ok and len(adapter.requests) == 3
    assert tuple(m.model_dump_json() for m in f.history) == original
    assert not any(m.name == REFERENCE_NAME for m in result.messages)
    assert all(c.result.success for c in result.tool_calls)
    assert [
        any(t.name == "evidence_search" for t in req.tools) for req in adapter.requests
    ] == [False, True, True]
    for req in adapter.requests:
        assert not any(
            isinstance(b, MalformedToolBlock) for b in partition_messages(req.messages)
        )
        assert sum(m.name == REFERENCE_NAME for m in req.messages) <= 1
    assert any(
        f.data["record"] in (m.content or "") for m in adapter.requests[-1].messages
    )
    return adapter.requests[0].messages, events.events[-1].adaptive_hits


def test_opt_in_and_explicit_path(monkeypatch):
    monkeypatch.delenv("TASKMIND_ADAPTIVE_STRATEGY", raising=False)
    assert configured() == Strategy.BASELINE
    monkeypatch.setenv("TASKMIND_ADAPTIVE_STRATEGY", "record_preview_v2")
    assert configured() == V2
    assert requested_record("查看 logs/stock.txt 中的 SKU-123") == (
        "logs/stock.txt",
        "SKU-123",
    )


@pytest.mark.parametrize(
    "query",
    [
        "SKU-123",
        "stock.txt SKU-123 SKU-124",
        "stock.txt other.txt SKU-123",
        "请汇总 stock.csv、other.csv 中 SKU-11495 的 qty",
        "stock.csv 和other.csv 都有 SKU-11495 吗？",
        "请核对 stock.csv 中 SKU-11495 的现值，看今天是否有变化",
        "stock.txt 最新 SKU-123",
        "current stock.txt SKU-123",
        "请以最后一次读取为准 stock.txt SKU-123",
        "../stock.txt SKU-123",
        "a/../stock.txt SKU-123",
        r"D:\stock.txt SKU-123",
        "/stock.txt SKU-123",
        "比较 stock.txt 中的 SKU-123",
        "stock.txt SKU",
    ],
)
def test_decline_ambiguous_or_fresh_queries(query):
    assert requested_record(query) is None


def test_projection_must_be_unambiguous_without_a_header():
    key = "SKU-11495"
    assert _standalone_row("stock.txt", key, key + " qty=5 area=2")
    assert not _standalone_row("stock.csv", key, key + ",1465,5625")
    assert not _standalone_row("stock.tsv", key, key + "\t1465\t5625")
    assert not _standalone_row("stock.txt", key, "SKU-12345 qty=4 backup=" + key)
    assert not _standalone_row("stock.txt", key, key + " 1465 5625")


@pytest.mark.parametrize("strategy", [Strategy.BASELINE, V2])
async def test_visible_after_rebuild_and_count_once(tmp_path, strategy):
    f = await fixture(tmp_path)
    messages, hits = await run(f, strategy)
    receipt = next(m for m in messages if m.tool_call_id == "past_0")
    assert (f.data["record"] in receipt.content) == (strategy == V2)
    assert hits == int(strategy == V2)
    if strategy == V2:
        payload = ToolResult.model_validate_json(receipt.content)
        assert (
            payload.output_truncated
            and payload.output_sha256 == f.receipt.output_sha256
        )
        assert payload.evidence_id == f.receipt.evidence_id


@pytest.mark.parametrize("change", ["other_path", "reread_without_key", "latest"])
async def test_no_wrong_source_or_older_version(tmp_path, change):
    f = await fixture(tmp_path)
    if change == "other_path":
        f.query = f.query.replace("stock.txt", "other.txt")
    elif change == "latest":
        f.query = "请以最后一次读取的版本为准。" + f.query
    else:
        old = f.history[3]
        newer = old.tool_calls[0].model_copy(
            update={"arguments": {"path": "stock.txt"}}
        )
        f.history[3] = old.model_copy(update={"tool_calls": (newer,)})
    messages, hits = await run(f, V2)
    assert hits == 0 and not any(
        f.data["record"] in (m.content or "") for m in messages
    )


@pytest.mark.parametrize("pos", [265, 925])
async def test_truncated_history_requires_explicit_lookup(tmp_path, pos):
    f = await fixture(tmp_path, size=1000, position=pos)
    assert f.receipt.output_truncated
    assert (f.data["record"] in f.receipt.output) == (pos == 265)
    messages, hits = await run(f, V2)
    msg = next(m for m in messages if m.tool_call_id == "past_0")
    payload = ToolResult.model_validate_json(msg.content)
    assert hits == 1 and payload.output_truncated
    assert payload.evidence_id == f.receipt.evidence_id
    assert payload.output_chars == 26000
    assert f.data["record"] not in payload.output


async def test_rolling_summary_keeps_reference_without_body(tmp_path):
    f = await fixture(tmp_path)
    messages, hits = await run(f, V2, turns=31)
    assert hits == 1 and not any(m.tool_call_id == "past_0" for m in messages)
    ref = next(m for m in messages if m.name == REFERENCE_NAME)
    assert ref.role == MessageRole.USER and ref.content == messages[-2].content
    assert json.loads(ref.content)["evidence_id"] == f.receipt.evidence_id
    assert not any(f.data["record"] in (m.content or "") for m in messages)


@pytest.mark.parametrize("spare", [True, False])
async def test_whole_round_eviction_respects_both_budgets(tmp_path, spare):
    f = await fixture(tmp_path)
    preview = await bind(f)
    manager = ContextManager(
        context_settings=ContextSettings(
            _env_file=None,
            context_preferred_input_tokens=6400,
            context_tool_result_budget_ratio=0.35,
        )
    )
    args = dict(
        history_count=len(f.history),
        provider="deepseek",
        model="deepseek-flash",
        max_output_tokens=2048,
    )
    messages = tuple(f.history) + (Message(role=MessageRole.USER, content=f.query),)
    if not spare:
        messages += (Message(role=MessageRole.USER, content="wait " * 4000),)
    original = await manager.prepare(messages, **args)
    decision = await manager.prepare(messages, record_preview=preview, **args)
    assert decision.removed_tool_rounds == 1
    assert decision.tool_result_tokens_after <= decision.tool_result_budget_tokens
    assert decision.prepared_input_tokens <= decision.input_budget
    assert decision.prepared_input_tokens == manager.estimator.estimate_request(
        decision.messages, tools=(), provider="deepseek", model="deepseek-flash"
    )
    assert not any(m.tool_call_id == "past_0" for m in decision.messages)
    assert not any(
        isinstance(b, MalformedToolBlock) for b in partition_messages(decision.messages)
    )
    assert preview.visible(decision.messages) == spare
    if not spare:
        assert decision == original


async def test_scope_and_archive_integrity(tmp_path, monkeypatch):
    f = await fixture(tmp_path)
    assert await bind(f, conversation_id="different") is None
    assert await bind(f, conversation_id=None) is None
    assert await bind(f, allowed=frozenset({"read_file", "tool_search"})) is None
    assert await bind(f, available={"tool_search"}) is None
    assert await bind(f, available={"read_file"}) is None
    assert await bind(f, available={"read_file", "evidence_read"})

    async def fail(**kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(f.store, "matches_read_file", fail)
    assert await bind(f) is None


async def test_reject_tampered_receipts_and_untrusted_call_ids(tmp_path):
    f = await fixture(tmp_path)
    original = f.history[2]
    for changes in (
        dict(output=f.receipt.output.replace("qty=", "qty?")),
        dict(evidence_id="abcd"),
        dict(output_sha256="a" * 64),
        dict(output_chars=999),
        dict(evidence_error="archival failed"),
        dict(success=False),
        dict(tool_name="other"),
        dict(tool_call_id="bad"),
        dict(evidence_id="a" * 32),
    ):
        result = f.receipt.model_copy(update=changes)
        f.history[2] = original.model_copy(update={"content": result.model_dump_json()})
        assert await bind(f) is None
    f.history[2] = original
    assert requested_call_id(f.history, f.query) == "past_0"
    assert requested_call_id([*f.history, f.history[1]], f.query) is None
    for name in ("run_shell_command", "write_file", "read_file"):
        call = ToolCall(id="later", name=name, arguments={"path": "./stock.txt"})
        msg = Message(role=MessageRole.ASSISTANT, tool_calls=(call,))
        assert requested_call_id([*f.history, msg], f.query) is None
    f.history[1] = f.history[1].model_copy(update={"tool_calls": ()})
    assert await bind(f) is None


@pytest.mark.parametrize(
    "size,position", [(710, 19), (710, 692), (1000, 19), (1000, 750)]
)
async def test_existing_head_or_tail_row_keeps_the_original_projection(
    tmp_path, size, position
):
    f = await fixture(tmp_path, size=size, position=position)
    baseline, _ = await run(f, Strategy.BASELINE)
    candidate, hits = await run(f, V2)
    old = next(m for m in baseline if m.tool_call_id == "past_0")
    assert "[tool result compacted:" in old.content
    assert f.data["record"] in old.content
    assert candidate == baseline
    assert hits == 0


async def test_partial_row_with_visible_identifier_still_needs_projection(tmp_path):
    f = await fixture(tmp_path)
    preview = await bind(f)
    marker = "[tool result compacted: tool=read_file; tool_call_id=past_0; ...]"
    cut = f.history[2].model_copy(update={"content": f.data["key"] + "\n" + marker})
    new = preview.project((f.history[1], cut))
    assert f.data["record"] in ToolResult.model_validate_json(new[1].content).output
