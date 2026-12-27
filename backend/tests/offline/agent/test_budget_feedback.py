"""Exercise feedback with real workspace reads, SQLite evidence and scripted replies."""

from types import SimpleNamespace

import pytest

from app.agent.budget import RunBudget, RunBudgetConfig
from app.agent.budget_feedback import BudgetFeedback
from app.agent.budget_scope import BudgetScope
from app.agent.context_session import RuntimeContextSession
from app.agent.events import AgentEvent, AgentEventType, InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.checkpoint import SQLiteCheckpointStore
from app.context import (
    ContextManager,
    ContextSettings,
    ConversationSummaryState,
    MalformedToolBlock,
    RollingConversationSummary,
    partition_messages,
)
from app.context.elastic import BudgetMode
from app.evidence import EvidenceRecorder, SQLiteEvidenceStore
from app.models.types import Message, ModelUsage, ToolCall
from app.tools import ToolRegistry
from app.tools.builtin.read_file import ReadFileTool
from tests.offline.agent.test_agent_runtime import (
    DeterministicTokenEstimator,
    fake_registry,
    model_response,
)

FILES = ("a.txt", "b.txt", "c.txt", "d.txt")
BASE, HIGH = 1575, 2700


def usage(step):
    return ModelUsage(
        input_tokens=100 + step * 700,
        output_tokens=10,
        total_tokens=110 + step * 700,
        cached_input_tokens=step * 700,
        uncached_input_tokens=100,
        model_calls=1,
    )


async def read_chain(
    root,
    mode=BudgetMode.DYNAMIC,
    *,
    paths=FILES[:3],
    record=True,
    trace=True,
    reply_overrides=None,
    budget=None,
    ceiling=None,
    history=(),
    run_args=None,
    handler=None,
    **runtime_kwargs,
):
    for name in FILES:
        (root / name).write_text(name + ":" + "x" * 480, encoding="utf8")
    tools = ToolRegistry()
    tools.register(ReadFileTool(root))
    store = SQLiteEvidenceStore(root / "evidence.db")
    await store.initialize()
    replies = [
        model_response(
            tool_calls=(
                ToolCall(id=f"r{i}", name="read_file", arguments={"path": path}),
            ),
            usage=usage(i),
        )
        for i, path in enumerate(paths)
    ]
    for i, changes in (reply_overrides or {}).items():
        replies[i] = replies[i].model_copy(update=changes)
    replies.append(model_response(content="done", usage=usage(len(paths))))
    registry, adapter = fake_registry(replies)
    handler = handler or InMemoryEventHandler()
    manager = ContextManager(
        estimator=DeterministicTokenEstimator(),
        context_settings=ContextSettings(
            _env_file=None,
            context_preferred_input_tokens=10_000,
            context_budget_mode=mode,
            context_budget_trace=trace,
            context_compact_input_tokens=ceiling,
        ),
    )
    runtime = AgentRuntime(
        registry,
        tools,
        provider="fake",
        max_output_tokens=128,
        context_manager=manager,
        tool_output_recorder=EvidenceRecorder(store) if record else None,
        run_budget_config=RunBudgetConfig(_env_file=None, **(budget or {})),
        **runtime_kwargs,
    )
    result = await runtime.run(
        "依次读取样本文件。",
        conversation_id="sample",
        event_handler=handler,
        history=history,
        **(run_args or {}),
    )
    assert result.ok, result.error
    starts = [e for e in handler.events if e.type == AgentEventType.MODEL_STARTED]
    ends = [e for e in handler.events if e.type == AgentEventType.MODEL_COMPLETED]
    assert len(starts) == len(ends) == len(adapter.requests) == len(paths) + 1
    for request in adapter.requests:
        assert not any(
            isinstance(b, MalformedToolBlock)
            for b in partition_messages(request.messages)
        )
    return SimpleNamespace(
        starts=starts, ends=ends, requests=adapter.requests, store=store, result=result
    )


@pytest.mark.parametrize(
    "mode", [BudgetMode.BASE, BudgetMode.WATERMARK, BudgetMode.DYNAMIC]
)
async def test_retain_whole_rounds_without_changing_evidence_or_usage(tmp_path, mode):
    run = await read_chain(tmp_path, mode)
    for call in run.result.tool_calls:
        receipt = call.result
        assert receipt.success
        doc = await run.store.resolve(receipt.evidence_id, conversation_id="sample")
        assert doc.content == receipt.output
    assert run.result.usage.total_tokens == sum(usage(i).total_tokens for i in range(4))
    start = run.starts[-1]
    assert BASE < start.tool_result_tokens_before < HIGH
    assert run.ends[0].request_prefix.preserved is None
    allocation = start.tool_budget_allocation
    if mode == BudgetMode.BASE:
        assert all(e.tool_budget_allocation is None for e in run.starts)
        assert start.tool_result_budget_tokens == BASE
        assert start.removed_tool_rounds == 1
        assert not run.ends[-1].request_prefix.preserved
    else:
        assert run.starts[0].tool_budget_allocation.reason == "no_signal"
        assert allocation.mode == mode and allocation.base == BASE
        assert allocation.effective == (
            HIGH if mode == BudgetMode.WATERMARK else start.tool_result_tokens_before
        )
        assert start.tool_result_budget_tokens == allocation.effective
        assert (
            AgentEvent.model_validate_json(
                start.model_dump_json()
            ).tool_budget_allocation
            == allocation
        )
        assert start.removed_tool_rounds == 0
        assert run.ends[-1].request_prefix.preserved
        previous = run.requests[-2].messages
        assert run.requests[-1].messages[: len(previous)] == previous


async def test_trace_switch_does_not_disable_budgeting(tmp_path):
    run = await read_chain(tmp_path, trace=False)
    assert all(e.tool_budget_allocation is None for e in run.starts)
    last = run.starts[-1]
    assert last.tool_result_budget_tokens == last.tool_result_tokens_before > BASE
    assert run.ends[-1].request_prefix.preserved


@pytest.mark.parametrize("mode", [BudgetMode.WATERMARK, BudgetMode.DYNAMIC])
async def test_growth_above_high_resumes_base_projection(tmp_path, mode):
    run = await read_chain(tmp_path, mode, paths=FILES)
    assert run.starts[-2].tool_result_budget_tokens > BASE
    assert run.starts[-1].tool_result_tokens_before > HIGH
    assert run.starts[-1].tool_budget_allocation.reason == "above_high"
    assert run.starts[-1].tool_result_budget_tokens == BASE
    assert not run.ends[-1].request_prefix.preserved


@pytest.mark.parametrize(
    "options",
    [
        {"record": False},
        {"prefix_reuse_enabled": False},
        {"verification_mode": "observe"},
        {"budget": {"enabled": False}},
        {"budget": {"hard_model_calls": 4}},
        {"budget": {"warning_tokens": 200}},
        {"paths": ("a.txt", "b.txt", "./a.txt")},
        {"paths": ("missing.txt", "b.txt", "c.txt")},
        {"reply_overrides": {1: {"usage": ModelUsage()}}},
        {"reply_overrides": {1: {"usage": ModelUsage(input_tokens=13)}}},
    ],
)
async def test_ineligible_continuation_never_expands(tmp_path, options):
    run = await read_chain(tmp_path, **options)
    assert run.starts[-1].tool_budget_allocation.reason == "no_signal"
    assert run.starts[-1].tool_result_budget_tokens == BASE


@pytest.mark.parametrize(
    "patch",
    [
        {"model_calls": 0},
        {"model_calls": 2},
        {"cached_input_tokens": None},
        {"uncached_input_tokens": None},
        {"input_tokens": 90_000, "total_tokens": 90_010, "uncached_input_tokens": 1},
        {"total_tokens": 88},
        {"total_tokens": 0},
        {"output_tokens": 0, "total_tokens": 800},
        {"output_tokens": -1, "total_tokens": 799},
        {"cache_read_input_tokens": 701},
        {"cache_write_input_tokens": 101},
    ],
)
async def test_bad_usage_disables_expansion_even_after_a_good_receipt(tmp_path, patch):
    bad = ModelUsage.model_validate(usage(1).model_dump() | patch)
    run = await read_chain(tmp_path, reply_overrides={1: {"usage": bad}})
    assert run.starts[1].tool_budget_allocation.reason == "within_base"
    assert run.starts[-1].tool_result_tokens_before > BASE
    for start in run.starts[2:]:
        assert start.tool_budget_allocation.reason == "no_signal"
        assert start.tool_result_budget_tokens == BASE


@pytest.mark.parametrize("changed", [{"model": "snapshot-b"}, {"provider": "other"}])
async def test_response_routing_change_restarts_calibration(tmp_path, changed):
    stable = {"model": "snapshot-a"}
    run = await read_chain(
        tmp_path,
        BudgetMode.EMA,
        reply_overrides={0: stable, 1: stable, 2: stable | changed},
    )
    before, after = (e.tool_budget_allocation for e in run.starts[-2:])
    assert before.forecast != usage(1).input_tokens + before.delta
    assert after.forecast == usage(2).input_tokens + after.delta
    assert after.effective > BASE


async def test_parent_scope_keeps_original_budget_and_charges_child(tmp_path):
    parent = BudgetScope("parent", RunBudget(RunBudgetConfig(_env_file=None)), None)
    async with parent.activate(recovering=False):
        run = await read_chain(tmp_path)
        assert parent.calls == 4 and parent.tokens == 440
        assert all(e.tool_result_budget_tokens == BASE for e in run.starts)


async def test_forced_rebuild_discards_signal(tmp_path):
    run = await read_chain(tmp_path, ceiling=1_000)
    last = run.starts[-1]
    assert "ceiling" in last.context_triggers
    assert last.tool_budget_allocation.reason == "no_signal"
    assert last.tool_result_budget_tokens == BASE
    assert last.prefix_decision == "compact"


async def test_permission_narrowing_invalidates_prefix_and_rejects_forged_call(
    tmp_path, monkeypatch
):
    handler = InMemoryEventHandler()

    def scope(session):
        completed = sum(e.type == AgentEventType.TOOL_COMPLETED for e in handler.events)
        return frozenset() if completed >= 3 else None

    monkeypatch.setattr(
        RuntimeContextSession, "active_skill_tool_scope", property(scope)
    )
    run = await read_chain(tmp_path, paths=FILES, handler=handler)
    # After the third read the scripted model still attempts a fourth read.
    assert all(r.result.success for r in run.result.tool_calls[:3])
    rejected = run.result.tool_calls[-1].result
    assert not rejected.success and "allowed-tools" in rejected.error
    assert rejected.evidence_id is None
    assert run.requests[2].tools and not run.requests[3].tools
    assert run.ends[3].request_prefix.tools_changed
    assert not run.starts[3].cache_prefix_reused
    assert run.starts[3].tool_result_budget_tokens == BASE


async def test_existing_summary_cannot_be_masked_by_a_continuation(tmp_path):
    history = (
        Message(role="user", content="earlier"),
        Message(role="assistant", content="prior"),
    )
    state = ConversationSummaryState(
        summary=RollingConversationSummary(current_objective="continue here"),
        covered_message_count=len(history),
    )
    run = await read_chain(tmp_path, history=history, run_args={"summary_state": state})
    assert run.result.summary_state == state
    assert all(e.tool_result_budget_tokens == BASE for e in run.starts)
    assert all(
        any("continue here" in (m.content or "") for m in r.messages)
        for r in run.requests
    )


async def test_recovery_charges_existing_chain_and_never_uses_expansion(tmp_path):
    store = SQLiteCheckpointStore(tmp_path / "checkpoints.db")
    await store.initialize()
    await store.start(
        "original",
        conversation_id="sample",
        user_message=Message(role="user", content="依次读取样本文件。"),
    )
    assert await store.model_requests.reserve(
        request_id="pre-crash",
        owner_run_id="original",
        caller_run_id="original",
        kind="main",
        may_dispatch=lambda totals: True,
    )
    await store.model_requests.settle("pre-crash", usage(0), 110)
    await store.interrupt("original")
    run = await read_chain(
        tmp_path, checkpoint_store=store, run_args={"recovery_run_id": "original"}
    )
    assert all(e.tool_result_budget_tokens == BASE for e in run.starts)
    assert run.starts[0].run_budget_chargeable_tokens == 110
    ledger = await store.model_requests.snapshot_for_trace(run.result.run_id)
    assert (ledger.calls, ledger.tokens, ledger.unknown) == (5, 550, 0)


@pytest.mark.parametrize("change_model", [False, True])
async def test_ema_growth_and_rebuild_are_run_local(tmp_path, change_model):
    run = await read_chain(tmp_path, paths=FILES)
    feedback = BudgetFeedback()
    identity = ("fake", "model", 128)

    def update(i, delta, preserved=True):
        feedback.observe(
            records=(run.result.tool_calls[i],),
            usage=usage(i),
            estimate=100 + 1000 * i,
            identity=identity,
            response_identity=("fake", "v2" if change_model and i == 3 else "v1"),
            prefix_preserved=preserved,
            delta=delta,
        )
        return feedback.signal(identity, 10000)

    assert update(0, 0, False).growth == ()
    # The observed input grows by 700 while the estimator predicts 1000.
    signal = update(1, 1000)
    assert signal.ratio == pytest.approx(0.94)
    assert signal.growth == (1000,)
    assert feedback.signal(("fake", "other-model", 128), 10000) is None
    assert feedback.signal(("fake", "model", 512), 10000) is None
    signal = update(2, 1000)
    assert signal.growth == (1000, 1000)
    assert signal.ratio == pytest.approx(0.892)
    fresh = update(3, 1000, preserved=change_model)
    assert fresh.ratio == 1 and fresh.growth == ()
    assert fresh.prev_input == usage(3).input_tokens


async def test_untrusted_or_ambiguous_receipt_stops_feedback(tmp_path):
    run = await read_chain(tmp_path)
    first, second, *_ = run.result.tool_calls
    identity = ("fake", "model", 128)
    for patch in (
        {"output_sha256": "0" * 64},
        {"tool_call_id": "wrong"},
        {"output_truncated": True},
        {"evidence_error": "unavailable"},
        {"output_chars": 1},
        {"evidence_id": "short"},
        None,
    ):
        feedback = BudgetFeedback()
        if patch:
            invalid = first.model_copy(
                update={"result": first.result.model_copy(update=patch)}
            )
            records = (invalid,)
        else:
            records = (first, second)
        for group in (records, (second,)):
            feedback.observe(
                records=group,
                usage=usage(1),
                estimate=500,
                identity=identity,
                prefix_preserved=False,
                delta=0,
            )
            assert feedback.signal(identity, 10000) is None


@pytest.mark.parametrize(
    "mode, expected",
    [
        (BudgetMode.FIXED, HIGH),
        (BudgetMode.WATERMARK, HIGH),
        (BudgetMode.DYNAMIC, BASE),
    ],
)
async def test_only_dynamic_applies_soft_line_to_whole_request(
    tmp_path, mode, expected
):
    history = (Message(role="system", content="x" * 6000),)
    run = await read_chain(tmp_path, mode, history=history)
    last = run.starts[-1]
    assert last.original_estimated_input_tokens >= last.trigger_tokens
    assert BASE < last.tool_result_tokens_before <= HIGH
    assert last.tool_result_budget_tokens == expected
    if mode == BudgetMode.DYNAMIC:
        assert last.tool_budget_allocation.reason == "soft_limit"


async def test_model_forecast_uses_settled_input_and_estimated_growth(tmp_path):
    run = await read_chain(tmp_path, BudgetMode.USAGE)
    last = run.starts[-1].tool_budget_allocation
    assert last.forecast == usage(2).input_tokens + last.delta
    run = await read_chain(tmp_path, BudgetMode.GROWTH)
    choices = [e.tool_budget_allocation for e in run.starts[1:]]
    assert choices[-1].reserve == max(c.delta for c in choices)


async def test_truncated_input_stays_untrusted_even_with_an_archive(tmp_path):
    text = "large" * 5000
    (tmp_path / "large.txt").write_text(text, encoding="utf8")
    run = await read_chain(tmp_path, paths=("large.txt", *FILES[:3]))
    first = run.result.tool_calls[0].result
    assert first.output_truncated and first.output_chars == len(text)
    doc = await run.store.resolve(first.evidence_id, conversation_id="sample")
    assert doc.content == text
    assert all(s.tool_budget_allocation.reason == "no_signal" for s in run.starts)
