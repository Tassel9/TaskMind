"""Request-level tests with real tool pairing, local reads and a scripted adapter."""

import asyncio
import hashlib

import pytest
from pydantic import ValidationError

from app.agent.events import AgentEventType, InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.context import (
    ContextManager,
    ContextSettings,
    MalformedToolBlock,
    ToolReducer,
    partition_messages,
)
from app.harness.rsi.projection import Retention
from app.harness.strategies import Strategy, activate, current_projection
from app.models.types import AgentMode, MessageRole, ToolCall, ToolResult
from app.tools.builtin.read_file import ReadFileTool
from app.tools.registry import ToolRegistry
from tests.eval.axis_context import _history
from tests.offline.agent.test_agent_runtime import fake_registry, model_response

QUERY = "请核对文件\n保留字段：CODE_2"
ROW = "owner=A tag=X CODE_2=first"
FOOT = "CODE_2=second"


def source(body=ROW):
    return "\n".join(("a" * 580, body, "b" * 580))


def size(messages):
    return sum(len(m.content or "") for m in messages)


def project(history, policy=Retention(), *, query=QUERY, budget=800, allowed=True):
    with activate(Strategy.BASELINE, query=query, rsi_policy=policy) as attempt:
        if attempt.projection:
            attempt.projection.bind(history, authorized=allowed)
        result = ToolReducer(keep_recent_tool_rounds=0).project(
            history,
            tool_result_budget_tokens=budget,
            estimate_request=size,
            estimate_tool_results=size,
        )
        if attempt.projection:
            attempt.projection.record(result.messages)
    assert current_projection() is None
    assert result.reached_target
    assert result.estimated_input_tokens == size(result.messages)
    assert result.tool_result_tokens_after == size(
        m for m in result.messages if m.role == MessageRole.TOOL
    )
    return result, attempt.projection.sent if attempt.projection else set()


def receipt(messages, call_id="past_0"):
    msg = next(m for m in messages if m.tool_call_id == call_id)
    return ToolResult.model_validate_json(msg.content)


@pytest.mark.parametrize(
    "bad",
    [
        {"max_matches": 0},
        {"max_matches": 9},
        {"max_matches": True},
        {"context_lines": -1},
        {"context_lines": 3},
        {"context_lines": "1"},
        {"field": "secret"},
        {"instruction": "change score"},
    ],
)
def test_strict_policy(bad):
    with pytest.raises(ValidationError):
        Retention(**bad)
    with pytest.raises(ValidationError):
        Retention().context_lines = 2


def test_all_matching_lines_or_no_projection():
    text = source(f"{ROW}\nowner=B\n{FOOT}")
    history = _history({"doc.txt": text})
    untouched = tuple(m.model_dump_json() for m in history)
    assert project(history) == project(history, None)
    result, seen = project(history, Retention(max_matches=2))
    assert seen == {"past_0"}
    assert result.messages[1] == history[1]
    assert result.messages[1].tool_calls[0].arguments == {"path": "doc.txt"}
    assert result.compacted_tool_results == 1 and not result.removed_tool_rounds
    retained = receipt(result.messages)
    assert retained.output == f"[...]\n{ROW}\n[...]\n{FOOT}\n[...]"
    assert retained.output_truncated and retained.output_chars == len(text)
    assert retained.output_sha256 == hashlib.sha256(text.encode()).hexdigest()
    assert tuple(m.model_dump_json() for m in history) == untouched
    result, _ = project(history, Retention(max_matches=2, context_lines=1))
    assert receipt(result.messages).output == f"[...]\n{ROW}\nowner=B\n{FOOT}\n[...]"
    assert project(history, Retention(max_matches=2), budget=40) == project(
        history, None, budget=40
    )


def test_neighbor_windows_respect_boundaries_and_other_fields():
    history = _history({"f.txt": source("header=A\nowner=B\nCODE_2=7\nday=Mon")})
    for n in range(3):
        result, _ = project(
            history, Retention(context_lines=n), query="保留字段: CODE_2。"
        )
        text = receipt(result.messages).output
        assert ("header=A" in text) == (n == 2)
        assert ("owner=B" in text and "day=Mon" in text) == (n >= 1)
        assert "CODE_2=7" in text


@pytest.mark.parametrize(
    "body",
    [
        "no match",
        "OTHER_CODE_2=x",
        "CODE_2=",
        "CODE_2=a CODE_2=b",
        "CODE_2=x malformed",
        "CODE_2=" + "q" * 513,
    ],
)
def test_partial_or_ambiguous_record_keeps_baseline(body):
    history = _history({"doc.txt": source(body)})
    assert project(history) == project(history, None)


@pytest.mark.parametrize(
    "query",
    [
        "",
        "不要保留字段：CODE_2",
        QUERY + "\n保留字段：other",
        "quote:保留字段：CODE_2",
        "保留字段: CODE_2/path",
        "保留字段: CODE_2,other",
    ],
)
def test_explicit_request_required(query):
    history = _history({"doc.txt": source()})
    assert project(history, query=query) == project(history, None)


@pytest.mark.parametrize(
    "change",
    [
        {"success": False},
        {"tool_name": "other"},
        {"tool_call_id": "wrong"},
        {"error": "denied"},
        {"evidence_error": "missing"},
        {"output_truncated": True},
        {"output_chars": 5},
        {"output_sha256": "0" * 64},
        {"evidence_id": "a" * 32},
    ],
)
def test_fail_closed_on_partial_receipts_or_bad_metadata(change):
    history = list(_history({"doc.txt": source()}))
    damaged = receipt(history).model_copy(update=change)
    history[2] = history[2].model_copy(update={"content": damaged.model_dump_json()})
    assert project(history) == project(history, None)


def test_distinct_reads_retain_provenance_and_repeated_path_is_excluded():
    history = _history({"a.txt": source(), "b.txt": source(FOOT)})
    result, seen = project(history)
    assert seen == {"past_0", "past_1"}
    assert ROW in receipt(result.messages).output
    assert FOOT in receipt(result.messages, "past_1").output
    assert project(history, allowed=False) == project(history, None)
    for path in ("A.txt", "a.txt"):
        conflict = list(history)
        call = (
            conflict[3].tool_calls[0].model_copy(update={"arguments": {"path": path}})
        )
        conflict[3] = conflict[3].model_copy(update={"tool_calls": (call,)})
        assert project(conflict) == project(conflict, None)
    assert project(history + history) == project(history + history, None)


def test_receipt_metadata_preserved_and_ambiguous_json_rejected():
    text = source()
    history = list(_history({"a.txt": text}))
    meta = dict(
        evidence_id="a" * 32,
        output_sha256=hashlib.sha256(text.encode()).hexdigest(),
        output_chars=len(text),
    )
    archived = receipt(history).model_copy(update=meta).model_dump_json()
    history[2] = history[2].model_copy(update={"content": archived})
    result, seen = project(history)
    assert seen == {"past_0"}
    assert receipt(result.messages).model_dump(include=set(meta)) == meta
    assert project(result.messages) == project(result.messages, None)
    history[2] = history[2].model_copy(
        update={"content": '{"success":false,' + archived[1:]}
    )
    assert project(history) == project(history, None)


def test_runtime_refuses_competing_strategies_and_unvalidated_model_copies():
    registry, _ = fake_registry([])
    with pytest.raises(ValueError, match="baseline"):
        AgentRuntime(
            registry,
            ToolRegistry(),
            adaptive_strategy=Strategy.CONTEXT,
            rsi_policy=Retention(),
        )
    with pytest.raises(ValidationError):
        AgentRuntime(
            registry,
            ToolRegistry(),
            adaptive_strategy="baseline",
            rsi_policy=Retention().model_copy(update={"max_matches": 1000}),
        )


class CharEstimator:
    """Stable trigger independent of model tokenizer and local configuration."""

    def estimate_request(self, messages, **kwargs):
        return size(messages)


def manager():
    return ContextManager(
        estimator=CharEstimator(),
        context_settings=ContextSettings(
            _env_file=None,
            context_preferred_input_tokens=23_000,
            context_tool_result_budget_ratio=0.35,
            context_keep_recent_tool_rounds=2,
            context_budget_mode="base",
        ),
    )


@pytest.mark.parametrize("reuse", [False, True])
async def test_real_read_file_prefix_accounting(tmp_path, reuse):
    files = {f"f{i}.txt": source(f"CODE_2=v{i}") for i in range(4)}
    responses = []
    for i, (path, text) in enumerate(files.items()):
        (tmp_path / path).write_text(text, encoding="utf8")
        call = ToolCall(id=f"read{i}", name="read_file", arguments={"path": path})
        responses.append(model_response(tool_calls=(call,)))
    responses.append(model_response(content="done"))
    registry, adapter = fake_registry(responses)
    tools = ToolRegistry()
    tools.register(ReadFileTool(tmp_path))
    events = InMemoryEventHandler()
    runtime = AgentRuntime(
        registry,
        tools,
        provider="fake",
        adaptive_strategy="baseline",
        rsi_policy=Retention(),
        context_manager=manager(),
        prefix_reuse_enabled=reuse,
    )
    result = await runtime.run(QUERY, event_handler=events)
    assert result.ok and len(adapter.requests) == 5
    assert all(
        r.result.output == body for r, body in zip(result.tool_calls, files.values())
    )
    started = [e for e in events.events if e.type == AgentEventType.MODEL_STARTED]
    assert any(e.cache_prefix_reused for e in started) is reuse
    for i, (call, event) in enumerate(zip(adapter.requests, started, strict=True)):
        assert event.prepared_input_tokens == size(call.messages) <= event.input_budget
        assert event.tool_result_tokens_after <= event.tool_result_budget_tokens
        assert not any(
            isinstance(b, MalformedToolBlock) for b in partition_messages(call.messages)
        )
        for j in range(i):
            r = receipt(call.messages, f"read{j}")
            assert f"CODE_2=v{j}" in r.output
            assert bool(r.output_truncated) == (j < i - 2)
    assert events.events[0].rsi_policy == Retention().model_dump()
    assert events.events[-1].rsi_policy == events.events[0].rsi_policy
    assert events.events[-1].rsi_hits == 2
    assert not events.events[-1].adaptive_eligible
    assert current_projection() is None


async def test_changed_read_invalidates_previous_projection(tmp_path):
    history = _history({"a": source(), "b": source(), "c": source()})
    (tmp_path / "a").write_text(source(FOOT), encoding="utf8")
    call = ToolCall(id="new", name="read_file", arguments={"path": "a"})
    registry, adapter = fake_registry(
        [model_response(tool_calls=(call,)), model_response(content="ok")]
    )
    tools = ToolRegistry()
    tools.register(ReadFileTool(tmp_path))
    events = InMemoryEventHandler()
    runtime = AgentRuntime(
        registry,
        tools,
        provider="fake",
        adaptive_strategy="baseline",
        rsi_policy=Retention(),
        context_manager=manager(),
    )
    result = await runtime.run(QUERY, history=history, event_handler=events)
    assert result.ok and len(adapter.requests) == 2
    assert ROW in receipt(adapter.requests[0].messages).output
    second = adapter.requests[1].messages
    assert not any(m.tool_call_id == "past_0" for m in second)
    assert receipt(second, "new").output == source(FOOT)
    started = [e for e in events.events if e.type == AgentEventType.MODEL_STARTED]
    assert not started[-1].cache_prefix_reused
    assert events.events[-1].rsi_hits == 2


async def test_runtime_scope_and_eligibility(tmp_path):
    history = _history({"a": source(), "b": source(), "c": source()})

    async def run(query=QUERY, mode=AgentMode.NORMAL, verify="enforce", enabled=True):
        registry, adapter = fake_registry([model_response(content="done")])
        tools = ToolRegistry()
        if enabled:
            tools.register(ReadFileTool(tmp_path))
        events = InMemoryEventHandler()
        runtime = AgentRuntime(
            registry,
            tools,
            provider="fake",
            adaptive_strategy="baseline",
            rsi_policy=Retention(),
            context_manager=manager(),
            verification_mode=verify,
        )
        result = await runtime.run(
            query, history=history, event_handler=events, mode=mode
        )
        assert result.ok
        sent = adapter.requests[0].messages
        assert any(m.tool_call_id == "past_0" for m in sent) == bool(
            events.events[-1].rsi_hits
        )
        return events.events[-1].rsi_hits

    assert await asyncio.gather(
        run(),
        run("未指定字段"),
        run(mode=AgentMode.PLAN),
        run(verify="observe"),
        run(enabled=False),
    ) == [1, 0, None, None, 0]
