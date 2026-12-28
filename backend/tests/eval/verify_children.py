"""Live opt-in: one isolated AgentRuntime per source, no shared memory tools."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from app.agent.runtime import AgentRuntime
from app.memory.facts import _PROMPT, _validate_batch
from app.memory.fusion import render
from app.memory.ledger import FactLedger
from app.models.registry import ModelAdapterRegistry
from app.tools.registry import ToolRegistry
from tests.eval.memory_cases import cases
from tests.eval.memory_live import ALIAS, Flash, dump, hashed
from tests.eval.memory_pair import race_reference
from tests.eval.memory_parents import _ParentAdapter


async def run_case(case, out, sem):
    dest = out / (case["id"] + ".json")
    api = Flash(out / (case["id"] + ".calls.json"), sem)
    adapter = _ParentAdapter(api.adapter)
    registry = ModelAdapterRegistry(api.reg.settings)
    registry.register(
        "deepseek", lambda _: adapter, config=adapter.config, replace=True
    )

    async def child(sid, text):
        worker = AgentRuntime(
            registry,
            ToolRegistry(),
            provider="deepseek",
            model=ALIAS,
            system_prompt=_PROMPT,
            max_steps=1,
            max_output_tokens=4096,
        )
        result = await worker.run(
            json.dumps({"known_keys": [], "text": text}, ensure_ascii=False),
            conversation_id=sid,
        )
        if not result.ok or result.steps != 1 or result.tool_calls:
            raise RuntimeError("Failed or unexpected subagent result")
        return result.run_id, _validate_batch(result.content or "", text)

    try:
        with tempfile.TemporaryDirectory() as tmp:
            sources = {str(i): t for i, t in enumerate(case["history"])}
            root = Path(tmp)
            ledger = FactLedger(root, "shared")
            parent = ledger.begin("parent", sources)
            api.role = "child"
            async with asyncio.TaskGroup() as tasks:
                jobs = {k: tasks.create_task(child(k, v)) for k, v in sources.items()}
            props = {k: job.result()[1] for k, job in jobs.items()}
            ids = [job.result()[0] for job in jobs.values()]
            assert len(set(ids)) == len(props) == len(api.receipts)
            # One parent consolidating all siblings.
            ledger.commit(parent, props)
            assert ledger.commit(parent, props) == 0
            # Two parent runs working from the same snapshot. Every child output
            # is reused unchanged. Both commits race on separate connections.
            groups = [
                {k: v for k, v in sources.items() if int(k) % 2 == i} for i in range(2)
            ]
            writers = [FactLedger(root, "parents") for _ in groups]
            tickets = [w.begin(str(i), groups[i]) for i, w in enumerate(writers)]
            await asyncio.gather(
                *(
                    asyncio.to_thread(
                        w.commit, tickets[i], {k: props[k] for k in groups[i]}
                    )
                    for i, w in enumerate(writers)
                )
            )
            before, stats = await race_reference(
                root / "old", props, creating=case["category"] == "same_source"
            )
            contexts = {"legacy": before}
            states = {}
            for arm, book in [("siblings", ledger), ("two_parents", writers[0])]:
                records, blocked = book.view()
                msg = render(records, conflicts=blocked)
                contexts[arm] = msg.content if msg else ""
                states[arm] = {
                    "conflicts": blocked,
                    "visible": [r.fact.model_dump() for r in records],
                }
            assert states["siblings"]["conflicts"] == states["two_parents"]["conflicts"]
            answers = {}
            by_input = {}
            for arm, ctx in contexts.items():
                if ctx not in by_input:
                    by_input[ctx] = await api.answer(case, arm, ctx)
                answers[arm] = by_input[ctx]
            dump(
                dest,
                dict(
                    case=case,
                    task_hash=hashed(case),
                    child_ids=ids,
                    baseline=stats,
                    states=states,
                    arms=answers,
                ),
            )
    finally:
        await registry.close()
        await api.reg.close()


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--live", action="store_true", required=True)
    out = p.parse_args().out
    out.mkdir(exist_ok=False, parents=True)
    sem = asyncio.Semaphore(6)
    async with asyncio.TaskGroup() as batch:
        for case in cases(2):
            batch.create_task(run_case(case, out, sem))


if __name__ == "__main__":
    asyncio.run(main())
