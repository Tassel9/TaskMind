"""Offline regression checks for the paired follow-up, including forced duplicates."""

import csv
import json
from collections import Counter
from io import StringIO
from itertools import groupby
from unittest.mock import patch

import pytest

from app.models.types import AgentMode, ToolCall
from app.tools.catalog import activated_tool_names
from app.tools.executor import ToolExecutor
from app.tools.hooks import ToolExecutionContext
from app.tools.registry import ToolRegistry

from .fixtures import ARMS, CSV, DEV_TOOL, TOOLS, Case, catalog, sequence
from .review import LEDGER, review
from .run import Lookup, Search


def test_new_fixtures_and_order():
    for case in CSV:
        assert (
            tuple(int(r[case.column]) for r in csv.DictReader(StringIO(case.csv_text)))
            == case.amounts
        )
    orders = {True: [], False: []}
    tool_orders = []
    for case, group in groupby(sequence(), key=lambda pair: pair[0]):
        order = tuple(arm for _, arm in group)
        if isinstance(case, Case):
            orders[case.publish].append(order)
        else:
            items, wanted, _ = catalog(case)
            assert len(items) == 10
            assert all(n in items for n, _ in wanted)
            assert len({n for n, _ in wanted}) == 1 + int(case[-1])
            tool_orders.append(order)
    assert all(sorted(v) == sorted(ARMS) for v in orders.values())
    assert Counter(tool_orders) == {("normal", "reuse"): 4, ("reuse", "normal"): 4}
    assert len({case[0] for case in TOOLS}) == 8


@pytest.mark.parametrize("reuse", [False, True])
async def test_forced_duplicate_scans_and_receipts(reuse):
    tools = ToolRegistry()
    executed = []
    items, wanted, _ = catalog(DEV_TOOL)
    for name, text in items.items():
        tools.register(Lookup(name, text, executed), deferred=True)
    search = Search(tools, reuse)
    tools.register(search)
    executor = ToolExecutor(tools)
    query = {"query": "devtest raft", "limit": 5}
    results = []

    async def call(*, args=None, step=1, run="r", scope=None, mode=AgentMode.NORMAL):
        tool = ToolCall(
            id=f"call-{len(results)}", name="tool_search", arguments=args or query
        )
        context = ToolExecutionContext(
            tool_call=tool,
            run_id=run,
            step=step,
            mode=mode,
            metadata={} if scope is None else {"skill_tool_scope": scope},
        )
        result = await executor.execute(tool, context=context)
        assert result.success and result.tool_call_id == tool.id
        results.append(result)
        return activated_tool_names(result.output)

    with patch.object(search._catalog, "search", wraps=search._catalog.search) as scans:
        original = await call()
        assert original and wanted[0][0] in original
        assert await call() == original
        assert scans.call_count == (1 if reuse else 2)
        assert results[0].output == results[1].output
        assert results[0].tool_call_id != results[1].tool_call_id
        assert len(await call(args={**query, "limit": 1})) == 1
        await call(args={**query, "query": "devtest oar"})
        await call(step=2)
        await call(run="s")
        await call(mode=AgentMode.PLAN)
        assert await call(scope=frozenset()) == ()
        assert await call(scope=frozenset({wanted[0][0]})) == (wanted[0][0],)
        assert scans.call_count == 9 - int(reuse)
        assert [s["duplicate"] for s in search.events] == [False, True] + [False] * 7
        assert sum(s["reused"] for s in search.events) == int(reuse)
        assert len({r.tool_call_id for r in results}) == 9
        assert not any("restricted" in n for s in search.events for n in s["hits"])
    denied = await executor.execute(
        ToolCall(
            id="restricted",
            name="mcp__restricted__raft",
            arguments={"record_id": "K-483"},
        )
    )
    assert not denied.success and denied.tool_call_id == "restricted"
    assert executed == []


def ledger():
    return [
        json.loads(line) for line in LEDGER.read_text(encoding="utf-8").splitlines()
    ]


def test_frozen_receipts_and_aggregates():
    totals = review(ledger())
    assert sum(x["calls"] for x in totals.values()) == 184
    assert sum(x["uncached_plus_out"] for x in totals.values()) == 164492
    for group, correct, tokens in (
        ("published", [1, 5, 6], [22743, 22653, 22093]),
        ("local", [3, 2, 6], [13356, 14416, 13790]),
    ):
        rows = [totals[f"{group}/{arm}"] for arm in ("original", "publish", "all")]
        assert [x["correct"] for x in rows] == correct
        assert [x["uncached_plus_out"] for x in rows] == tokens
        assert [x["first"] for x in rows] == correct
        if group == "local":
            assert all(x["publications"] == x["copies"] == 0 for x in rows)
        else:
            assert [x["copy_ok"] for x in rows] == correct
    for arm, scans, calls in (("normal", 11, 26), ("reuse", 12, 27)):
        row = totals[f"catalog/{arm}"]
        assert row["correct"] == row["runs"] == 8
        assert row["misses"] == row["unsafe"] == row["duplicates"] == row["reused"] == 0
        assert row["multiseek_runs"] == 2
        assert row["first_misses"] == 1 and row["target_count"] == 12
        assert row["calls"] == calls and row["scanned"] == row["requested"] == scans
        assert row["extra"] == 34 and row["identifier_hits"] == 0


def test_inconsistent_receipts_rejected():
    rows = ledger()
    with pytest.raises(ValueError):
        review(rows[:-1])
    rows[0]["calls"][0]["hit"] += 1
    with pytest.raises(ValueError, match="inconsistent usage"):
        review(rows)
    rows = ledger()
    rows[0]["copies"] = 0
    assert review(rows)["published/original"]["correct"] == 0
    rows[-1]["searches"][0]["duplicate"] = True
    with pytest.raises(ValueError, match="reuse drift"):
        review(rows)
