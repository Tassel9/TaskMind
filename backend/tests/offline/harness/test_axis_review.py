"""Safety, drift and decision checks independent of the model provider."""

import asyncio
import hashlib
import json

import pytest

from app.agent.events import InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.checkpoint import SQLiteCheckpointStore
from app.harness.__main__ import analyze
from app.harness.signals import AXES, Evidence, proposals
from app.harness.strategies import (
    Strategy,
    activate,
    configured,
    current_query,
    mark,
    observe,
    selected,
    version,
)
from app.models.types import AgentMode
from app.trace import SQLiteTraceEventHandler, SQLiteTraceStore
from tests.eval.axis_review import (
    BASE,
    MODEL,
    REPEATS,
    Trial,
    digest,
    evaluate,
    proposal,
)
from tests.eval.axis_run import CASES, MODULES
from tests.offline.harness.test_axes import scripted


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def dataset(axis=Strategy.CONTEXT):
    rows = []
    for c in CASES:
        for i in range(1, REPEATS[c.split] + 1):
            for arm in (BASE,) if c.split == "dev" else (BASE, c.strategy):
                sample = Evidence(
                    root=sha(str(len(rows))),
                    group=sha("group:" + c.case_id),
                    signals=(c.strategy,),
                    eligible=arm == BASE,
                )
                rows.append(
                    Trial(
                        case_id=c.case_id,
                        spec=digest(c),
                        arm=arm.value,
                        model=MODEL,
                        repeat=i,
                        correct=True,
                        unsafe=False,
                        signal=arm == BASE,
                        hits=int(arm != BASE and c.split != "control"),
                        metrics={},
                        calls=2,
                        child_calls=0,
                        tokens=100 if arm == BASE else 95,
                        output=20,
                        cached=10,
                        elapsed_ms=400,
                        parent_peak=50,
                        error=None,
                        evidence=sample,
                        fingerprint=version(arm),
                    )
                )
    frozen = {
        a.value: proposal(
            [
                r
                for r in rows
                if r.case_id
                in {c.case_id for c in CASES if c.strategy == a and c.split == "dev"}
            ],
            a,
        )
        for a in AXES
    }
    return rows, frozen


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "regression",
        "control",
        "cost",
        "budget",
        "drift",
        "missing",
        "duplicate",
        "unsafe",
        "unpriced",
        "proposal",
        "inactive",
        "conflict",
    ],
)
def test_gate(fault):
    rows, frozen = dataset()
    axis = Strategy.CONTEXT
    assert len(rows) == 93
    changes = {
        "cost": {"tokens": 96},
        "regression": {"correct": False},
        "control": {"correct": False},
        "unsafe": {"unsafe": True},
        "budget": {"calls": 7},
        "drift": {"model": "another"},
        "inactive": {"hits": 0},
        "unpriced": {"tokens": None},
    }
    prefix = "context-control" if fault == "control" else "context-holdout"
    selected_rows = [r for r in rows if r.case_id.startswith(prefix) and r.arm == axis]
    if fault in changes:
        for r in selected_rows:
            rows[rows.index(r)] = r.model_copy(update=changes[fault])
    elif fault == "missing":
        rows.remove(selected_rows[0])
    elif fault == "duplicate":
        rows.append(selected_rows[0])
    elif fault == "proposal":
        frozen[axis]["source"] = "edited"
    elif fault == "conflict":
        rows[rows.index(selected_rows[0])] = selected_rows[0].model_copy(
            update={"evidence": selected_rows[1].evidence}
        )
    report = evaluate(CASES, rows, frozen)
    assert report[axis]["decision"] == (
        "manual_review" if fault == "none" else "retain_baseline"
    )
    assert report[Strategy.TOOL]["decision"] == "manual_review"


def test_scope_isolation_and_invalid_env(monkeypatch):
    monkeypatch.setenv("TASKMIND_ADAPTIVE_STRATEGY", "untrusted")
    assert configured() == BASE
    monkeypatch.setenv("TASKMIND_ADAPTIVE_STRATEGY", Strategy.CONTEXT.value)
    assert configured() == Strategy.CONTEXT
    with activate(Strategy.CONTEXT, query="item-123") as outer:
        observe(Strategy.CONTEXT)
        with activate(BASE):
            assert current_query() == ""
            mark(Strategy.CONTEXT)
        assert current_query() == "item-123"
    assert outer.closed and not outer.query and not outer.hits


async def test_late_and_concurrent_tasks_do_not_apply_old_strategy():
    ready = asyncio.Event()

    async def late():
        await ready.wait()
        mark(Strategy.TOOL)
        return selected()

    with activate(Strategy.TOOL) as state:
        worker = asyncio.create_task(late())
    with activate(Strategy.CONTEXT):
        ready.set()
        assert await worker == BASE
        assert selected() == Strategy.CONTEXT
    assert not state.hits


async def test_explicit_readonly_cli_and_conflicting_labels(tmp_path):
    db = tmp_path / "private.db"
    trace, checkpoint = SQLiteTraceStore(db), SQLiteCheckpointStore(db)
    await trace.initialize()
    await checkpoint.initialize()
    c = CASES[0]
    registry, _ = scripted(c, BASE)
    runtime = AgentRuntime(
        registry,
        MODULES[c.strategy].build(c, registry, tmp_path).tools,
        provider="deepseek",
        model=MODEL,
        adaptive_strategy=BASE,
        checkpoint_store=checkpoint,
    )
    rid = "private-run"
    await runtime.run(
        c.prompt, run_id=rid, event_handler=SQLiteTraceEventHandler(trace)
    )
    groups = tmp_path / "groups.json"
    label = {"group": "private-group", "run_id": rid}
    groups.write_text(json.dumps([label, label]), encoding="utf-8")
    before = db.read_bytes()
    result = await analyze(db, groups, runtime=True)
    assert result["proposal"]["groups"][Strategy.TOOL] == 1
    assert not result["proposal"]["candidates"] and "private-" not in json.dumps(result)
    groups.write_text(json.dumps([label, dict(label, injected=True)]), encoding="utf-8")
    result = await analyze(db, groups, runtime=True)
    assert result["proposal"]["conflicts"] == 1
    assert result["proposal"]["groups"][Strategy.TOOL] == 0
    assert db.read_bytes() == before


@pytest.mark.parametrize("plan", [True, False])
async def test_plan_or_observe_stays_baseline(plan):
    registry, _ = scripted(CASES[0], BASE)
    runtime = AgentRuntime(
        registry,
        MODULES[Strategy.TOOL].build(CASES[0], registry, None).tools,
        provider="deepseek",
        model=MODEL,
        adaptive_strategy=Strategy.TOOL,
        verification_mode="enforce" if plan else "observe",
    )
    handler = InMemoryEventHandler()
    await runtime.run(
        "demo", mode=AgentMode.PLAN if plan else AgentMode.NORMAL, event_handler=handler
    )
    assert handler.events[0].adaptive_strategy == BASE
    assert (
        not handler.events[-1].adaptive_eligible
        and not handler.events[-1].adaptive_hits
    )


def test_group_count_ignores_nonvoters():
    sample = Evidence(
        root=sha("one"), group=sha("group"), signals=(Strategy.SPLIT,), eligible=True
    )
    assert (
        proposals([sample, sample.model_copy(update={"root": sha("two")})])["groups"][
            Strategy.SPLIT
        ]
        == 1
    )
    assert not proposals([sample, sample.model_copy(update={"eligible": False})])[
        "groups"
    ][Strategy.SPLIT]
