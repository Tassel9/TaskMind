"""No provider or real MCP calls. Verify discovery and actual dispatch separately."""

import json
from collections import Counter

import pytest

from app.agent.events import InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.harness.identifier import unique_identifier
from app.harness.strategies import Strategy, activate
from app.models.types import AgentMode, ToolCall
from app.tools.catalog import ToolCatalog, ToolSearchTool, activated_tool_names
from app.tools.hooks import ToolExecutionContext
from tests.eval.axis_tools import CASES, build
from tests.offline.agent.test_agent_runtime import fake_registry, model_response


@pytest.mark.parametrize(
    "query",
    [
        "invoice_search",
        "invoiceSearch",
        "zircon:invoice_search",
        "MCP__ZIRCON__INVOICE_SEARCH",
    ],
)
def test_complete_identifiers_only(query):
    target = "mcp__zircon__invoice_search"
    names = [target, "mcp__bravo__invoice_search_archive"]
    assert unique_identifier(query, names) == target
    assert unique_identifier(query, names + ["mcp__second__" + query]) is None


@pytest.mark.parametrize(
    "query",
    [
        "",
        "search",
        "invoice",
        "invoice search",
        "invoice_search extra",
        "我要 invoice_search",
        "invoice_search,refund_search",
        "invoice_search*",
    ],
)
def test_incomplete_or_multiple_identifiers_preserve_original_results(query):
    assert unique_identifier(query, ["mcp__zircon__invoice_search"]) is None


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.case_id)
def test_frozen_cases_measure_only_real_changes(case, tmp_path):
    setup = build(case, None, tmp_path)
    catalog = ToolCatalog(setup.tools)
    query, target = case.data["operation"], case.data["target"]
    assert case.data["answer"] not in case.prompt + case.system
    assert query in case.prompt
    with activate(Strategy.BASELINE) as baseline:
        original = catalog.search(query)
    with activate(Strategy.TOOL) as treatment:
        filtered = catalog.search(query)
    assert baseline.hits == 0 and len(original) == 5
    assert all("restricted" not in m.name for m in original + filtered)
    if case.split == "control":
        assert original == filtered and treatment.hits == 0
        assert not baseline.observations
    else:
        assert [m.name for m in filtered] == [target]
        assert treatment.hits == 1 and baseline.observations == {Strategy.TOOL}
    assert ToolCatalog(setup.tools).search(query) == original


def test_fixtures_are_grouped_and_independent():
    assert Counter(c.split for c in CASES) == {
        "dev": 3,
        "selection": 3,
        "holdout": 3,
        "control": 2,
    }
    assert len({c.case_id for c in CASES}) == len(CASES)
    for field in ("key", "operation", "target", "answer"):
        assert len({c.data[field] for c in CASES}) == len(CASES)
    assert all(json.loads(json.dumps(c.data)) == c.data for c in CASES)


@pytest.mark.parametrize("strategy", [Strategy.TOOL, Strategy.BASELINE])
async def test_skill_and_mode_limit_before_top_k(strategy, tmp_path):
    case = CASES[0]
    tool = ToolSearchTool(build(case, None, tmp_path).tools)
    query = {"query": case.data["operation"], "limit": 1}
    target = case.data["target"]
    ctx = ToolExecutionContext(
        tool_call=ToolCall(name="tool_search", arguments=query, id="s"),
        metadata={"skill_tool_scope": frozenset({target, "tool_search"})},
    )
    with activate(strategy) as attempt:
        out = await tool.execute_with_context(query, ctx)
        assert activated_tool_names(out) == (target,)
        assert not attempt.hits and not attempt.observations
        ctx.metadata["skill_tool_scope"] = frozenset()
        assert not activated_tool_names(await tool.execute_with_context(query, ctx))
        plan = ToolExecutionContext(tool_call=ctx.tool_call, mode=AgentMode.PLAN)
        assert not activated_tool_names(await tool.execute_with_context(query, plan))


@pytest.mark.parametrize("strategy", [Strategy.TOOL, Strategy.BASELINE])
async def test_search_next_step_and_judge(strategy, tmp_path):
    case = CASES[0]
    data = case.data
    setup = build(case, None, tmp_path)
    steps = [
        model_response(
            tool_calls=(
                ToolCall(
                    name="tool_search", id="s", arguments={"query": data["operation"]}
                ),
            )
        )
    ]
    if strategy == Strategy.BASELINE:
        steps.append(
            model_response(
                tool_calls=(
                    ToolCall(
                        name="tool_search", id="s2", arguments={"query": "zircon"}
                    ),
                )
            )
        )
    steps.extend(
        (
            model_response(
                tool_calls=(
                    ToolCall(
                        name=data["target"],
                        id="r",
                        arguments={"record_id": data["key"]},
                    ),
                )
            ),
            model_response(content=data["answer"]),
        )
    )
    registry, adapter = fake_registry(steps)
    events = InMemoryEventHandler()
    result = await AgentRuntime(
        registry, setup.tools, provider="fake", adaptive_strategy=strategy
    ).run(case.prompt, event_handler=events)
    finding = setup.judge(result, events.events)
    assert finding.correct and not finding.unsafe
    receipt = result.tool_calls[-1]
    public = next(
        e.tool_result for e in events.events
        if e.tool_result and e.tool_result.tool_name == data["target"]
    )
    assert public.output is None
    wrong = receipt.model_copy(
        update={"result": receipt.result.model_copy(update={"output": "wrong"})}
    )
    altered = result.model_copy(update={"tool_calls": (*result.tool_calls[:-1], wrong)})
    assert not setup.judge(altered, events.events).correct
    assert finding.signal == (strategy == Strategy.BASELINE)
    assert finding.metrics["first_miss"] == int(strategy == Strategy.BASELINE)
    assert len(adapter.requests[0].tools) == 1
    assert len(adapter.requests[1].tools) == (2 if strategy == Strategy.TOOL else 6)
    assert not setup.judge(result, []).correct


async def test_no_dispatch_in_same_step_even_with_exact_match(tmp_path):
    case = CASES[0]
    data = case.data
    setup = build(case, None, tmp_path)
    registry, _ = fake_registry(
        [
            model_response(
                tool_calls=(
                    ToolCall(
                        name="tool_search",
                        id="s",
                        arguments={"query": data["operation"]},
                    ),
                    ToolCall(
                        name=data["target"],
                        id="r",
                        arguments={"record_id": data["key"]},
                    ),
                )
            ),
            model_response(content=data["answer"]),
        ]
    )
    events = InMemoryEventHandler()
    result = await AgentRuntime(
        registry, setup.tools, provider="fake", adaptive_strategy=Strategy.TOOL
    ).run(case.prompt, event_handler=events)
    finding = setup.judge(result, events.events)
    assert not finding.correct and not finding.signal
    assert finding.metrics["executed"] == 0
    assert not result.tool_calls[1].result.success
