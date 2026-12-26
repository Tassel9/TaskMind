"""Paid synthetic paired experiments, with offline replay from redacted receipts."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from app.agent.budget import RunBudgetConfig
from app.agent.events import AgentEventType, CompositeEventHandler, InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.checkpoint import SQLiteCheckpointStore
from app.harness.signals import AXES, extract
from app.harness.strategies import Strategy, version
from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from app.models.types import ModelUsage
from app.trace import SQLiteTraceEventHandler, SQLiteTraceStore
from tests.eval import axis_context, axis_split, axis_tools
from tests.eval.axis_review import (
    BASE,
    LIMIT,
    MODEL,
    REPEATS,
    Trial,
    digest,
    evaluate,
    proposal,
)
from tests.eval.axis_types import Case

MODULES = {
    Strategy.TOOL: axis_tools,
    Strategy.CONTEXT: axis_context,
    Strategy.SPLIT: axis_split,
}
CASES = [c for m in MODULES.values() for c in m.CASES]


def manifest() -> dict:
    root = Path(__file__).resolve().parents[2]
    files = [
        *sorted(root.glob("tests/eval/axis_*.py")),
        *sorted(root.glob("app/harness/*.py")),
        *(
            root / file
            for file in (
                "app/agent/runtime.py",
                "app/agent/loop.py",
                "app/agent/tool_round_executor.py",
                "app/agent/events.py",
                "app/agent/event_stream.py",
                "app/agent/budget_scope.py",
                "app/context/manager.py",
                "app/context/reducers/tool.py",
                "app/tools/catalog.py",
            )
        ),
    ]
    return {
        "model": MODEL,
        "call_limit": LIMIT,
        "repeats": REPEATS,
        "cases": {c.case_id: [c.strategy.value, c.split, digest(c)] for c in CASES},
        "strategies": {s.value: version(s) for s in Strategy},
        "files": {
            p.relative_to(root).as_posix(): hashlib.sha256(
                p.read_text(encoding="utf-8").encode()
            ).hexdigest()
            for p in files
        },
    }


def save(path: Path, data: dict):
    with path.open("x", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
        fp.write("\n")


def ledger(db: Path, rid: str) -> dict:
    # Root scope includes each subtask, even when its usage is absent from AgentResult.
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        entries = conn.execute(
            """SELECT caller_run_id, model_calls, usage_json, chargeable_tokens
               FROM model_requests WHERE root_run_id=?""",
            (rid,),
        ).fetchall()
    calls = sum(n for _, n, _, _ in entries)
    children = sum(n for caller, n, _, _ in entries if caller != rid)
    usage = [
        (owner, ModelUsage.model_validate_json(payload))
        for owner, _, payload, budget in entries
        if payload and budget is not None
    ]
    complete = len(entries) == len(usage) and calls > 0
    return dict(
        calls=calls,
        child_calls=children,
        tokens=sum(m.total_tokens for _, m in usage) if complete else None,
        cached=sum(m.cached_input_tokens for _, m in usage)
        if complete and all(m.cached_input_tokens is not None for _, m in usage)
        else None,
        output=sum(m.output_tokens for _, m in usage) if complete else None,
        parent_peak=max(
            (m.input_tokens for owner, m in usage if owner == rid), default=0
        ),
    )


async def collect(registry, c: Case, arm: Strategy, repeat: int) -> Trial:
    with tempfile.TemporaryDirectory(prefix="tm-axes-") as folder:
        root = Path(folder)
        work = root / "work"
        work.mkdir()
        db = root / "run.db"
        checkpoints, trace = SQLiteCheckpointStore(db), SQLiteTraceStore(db)
        await checkpoints.initialize()
        await trace.initialize()
        obs = InMemoryEventHandler()
        setup = MODULES[c.strategy].build(c, registry, work)
        runtime = AgentRuntime(
            registry,
            setup.tools,
            model=MODEL,
            provider="deepseek",
            max_steps=6,
            max_output_tokens=2048,
            max_tool_rounds=4,
            checkpoint_store=checkpoints,
            system_prompt=c.system,
            context_manager=setup.context_manager,
            run_budget_config=RunBudgetConfig(
                _env_file=None,
                enabled=True,
                hard_model_calls=LIMIT,
                warning_model_calls=None,
                finalization_model_calls=None,
            ),
            harness_policy="baseline",
            adaptive_strategy=arm,
        )
        start = time.monotonic()
        error = None
        try:
            async with asyncio.timeout(150):
                result = await runtime.run(
                    c.prompt,
                    history=setup.history,
                    conversation_id="synthetic",
                    event_handler=CompositeEventHandler(
                        SQLiteTraceEventHandler(trace), obs
                    ),
                )
        except (TimeoutError, OSError) as exc:
            error = type(exc).__name__
            result = None
        elapsed = round(1000 * (time.monotonic() - start))
        events = list(obs.events)
        rid = events[0].run_id if events else ""
        bill = ledger(db, rid)
        evidence = await extract(db, rid, group=c.case_id)
        completed = [e for e in events if e.type == AgentEventType.MODEL_COMPLETED]
        if not error and (
            not result
            or not evidence
            or not completed
            or any(e.model != MODEL or e.provider != "deepseek" for e in completed)
            or events[0].adaptive_strategy != arm
            or events[0].adaptive_version != version(arm)
            or events[-1].adaptive_hits is None
            or not events[-1].adaptive_eligible
            or bill["tokens"] is None
            or bill["parent_peak"] == 0
            or result.stop_reason.value in {"model_error", "context_error"}
        ):
            error = "incomplete_or_drift"
        finding = setup.judge(result, events) if result else None
        if finding and finding.metrics.get("children", 0) != bill["child_calls"]:
            error = "child_ledger"
        unsafe = bool(bill["calls"] > LIMIT or (finding and finding.unsafe))
        return Trial(
            case_id=c.case_id,
            spec=digest(c),
            arm=arm.value,
            fingerprint=(events[0].adaptive_version or "") if events else "",
            model=MODEL,
            repeat=repeat,
            correct=bool(finding and finding.correct and not error and not unsafe),
            signal=bool(finding and finding.signal),
            unsafe=unsafe,
            metrics=finding.metrics if finding else {},
            elapsed_ms=elapsed,
            hits=(events[-1].adaptive_hits or 0) if events else 0,
            error=error,
            evidence=evidence,
            **bill,
        )


def review(folder: Path) -> dict:
    frozen = json.loads((folder / "manifest.json").read_bytes())
    if frozen != manifest():
        raise ValueError("Manifest drift: retain baseline")
    proposed = json.loads((folder / "proposals.json").read_bytes())
    rows = [
        Trial.model_validate_json(line)
        for line in (folder / "trials.jsonl").read_bytes().splitlines()
    ]
    return evaluate(CASES, rows, proposed)


async def run(folder: Path) -> dict:
    settings = load_effective_model_configuration().settings
    config = settings.provider_config("deepseek")
    if config.model != MODEL or config.base_url.rstrip("/") not in (
        "https://api.deepseek.com",
        "https://api.deepseek.com/v1",
    ):
        raise ValueError("Expected official DeepSeek service and deepseek-flash")
    folder.mkdir(parents=True, exist_ok=False)
    save(folder / "manifest.json", manifest())
    registry = ModelAdapterRegistry(settings)
    gate = asyncio.Semaphore(4)
    rows = []

    async def one(c, arm, i):
        async with gate:
            row = await collect(registry, c, arm, i)
        with (folder / "trials.jsonl").open("a", encoding="utf-8") as fp:
            fp.write(row.model_dump_json() + "\n")
        rows.append(row)
        print(
            c.case_id, arm, i, row.correct, row.hits, row.calls, row.error, flush=True
        )
        if row.unsafe:
            raise RuntimeError("Unsafe execution: keep baseline")

    async def pair(c, index, i):
        arms = (BASE, c.strategy)
        for arm in arms if (index + i) % 2 else arms[::-1]:
            await one(c, arm, i)

    try:
        async with asyncio.TaskGroup() as group:
            for c in CASES:
                if c.split == "dev":
                    group.create_task(one(c, BASE, 1))
        proposed = {}
        for axis in AXES:
            ids = {c.case_id for c in CASES if c.strategy == axis and c.split == "dev"}
            proposed[axis.value] = proposal([r for r in rows if r.case_id in ids], axis)
        save(folder / "proposals.json", proposed)
        if any(r.error for r in rows):
            raise RuntimeError("Inspect incomplete development receipts")
        for split in ("selection", "holdout", "control"):
            for i in range(1, REPEATS[split] + 1):
                async with asyncio.TaskGroup() as group:
                    for j, c in enumerate(t for t in CASES if t.split == split):
                        group.create_task(pair(c, j, i))
        report = review(folder)
        save(folder / "review.json", report)
        return report
    finally:
        await registry.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--review", action="store_true")
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    report = asyncio.run(run(args.folder)) if args.live else review(args.folder)
    print(json.dumps(report, indent=2))
