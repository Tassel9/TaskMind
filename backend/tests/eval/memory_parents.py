"""Concurrent parent runs on synthetic inputs in a fresh shared workspace."""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.agent.events import AgentEventType, InMemoryEventHandler
from app.agent.post_run_processor import PostRunProcessor
from app.agent.runtime import AgentRuntime
from app.memory import MemoryManager, MemoryReflectionConfig, PostRunMemoryReflector
from app.memory.fusion import FusionMemory, render
from app.memory.ledger import FactLedger
from app.models.adapter import ModelAdapter
from app.models.registry import ModelAdapterRegistry
from app.models.types import ModelRequest, ModelResponse
from app.tools.registry import ToolRegistry

_MODEL = "deepseek-flash"
_TERMINAL = {
    AgentEventType.MEMORY_REFLECTION_COMPLETED,
    AgentEventType.MEMORY_REFLECTION_SKIPPED,
    AgentEventType.MEMORY_REFLECTION_FAILED,
}


class _ParentAdapter(ModelAdapter):
    """Use the caller's non-streaming receipt path without mutating its registry."""

    def __init__(self, delegate: ModelAdapter):
        super().__init__(delegate.config)
        self.delegate = delegate

    async def complete(self, request: ModelRequest) -> ModelResponse:
        # Runtime can register tool_search even on an empty ToolRegistry.
        request = request.model_copy(
            update={"tools": (), "tool_choice": None, "temperature": 0}
        )
        response = await self.delegate.complete(request)
        if response.message.tool_calls:
            raise ValueError("Unexpected tool call in parent acknowledgement")
        return response

    async def close(self) -> None:
        # The caller owns the underlying adapter.
        pass


async def run_parents(
    root: Path, registry: ModelAdapterRegistry, sources: dict[str, str]
) -> dict:
    """Run independent sessions concurrently and inspect memory after post-run drain."""
    if len(sources) < 2:
        raise ValueError("At least two parent sessions are required")
    adapter = _ParentAdapter(registry.get("deepseek"))
    parents = ModelAdapterRegistry(registry.settings)
    parents.register("deepseek", lambda _: adapter, config=adapter.config, replace=True)
    # Refuse to feed any previous evaluation or user memory to the model.
    memory_dir = root / "memory"
    memory_dir.mkdir(parents=True, exist_ok=False)
    manager = MemoryManager(memory_dir, hybrid_search_enabled=False)
    engine = FusionMemory(
        FactLedger(manager.memory_dir, str(root.resolve())),
        registry,
        provider="deepseek",
        model=_MODEL,
    )
    manager.fusion = engine
    reflector = PostRunMemoryReflector(
        registry,
        config=MemoryReflectionConfig(
            _env_file=None,
            enabled=True,
            gate_enabled=True,
            provider="deepseek",
            model=_MODEL,
        ),
    )
    # Leave headroom above the extractor's 60 second request timeout.
    processor = PostRunProcessor(drain_timeout=90)
    events = {name: InMemoryEventHandler() for name in sources}

    async def run(name: str, text: str):
        runtime = AgentRuntime(
            parents,
            ToolRegistry(),
            provider="deepseek",
            model=_MODEL,
            system_prompt="仅回复三个字“已收到”，不加标点，不执行任何操作。",
            max_steps=1,
            max_output_tokens=64,
            memory_manager=manager,
            memory_reflector=reflector,
            post_run_submit=processor.submit,
        )
        return await runtime.run(text, conversation_id=name, event_handler=events[name])

    try:
        await manager.initialize()
        try:
            async with asyncio.TaskGroup() as group:
                tasks = {
                    name: group.create_task(run(name, text))
                    for name, text in sources.items()
                }
        finally:
            await processor.close()

        runs = {}
        run_ids = {}
        for name, task in tasks.items():
            result = task.result()
            run_ids[name] = result.run_id
            done = [e for e in events[name].events if e.type in _TERMINAL]
            if len(done) != 1:
                raise RuntimeError(f"Missing or duplicate post-run result for {name}")
            event = done[0]
            runs[name] = {
                "stop_reason": result.stop_reason.value,
                "error": result.error.type if result.error else None,
                "answer": result.content,
                "steps": result.steps,
                "tool_calls": len(result.tool_calls),
                "usage": result.usage.model_dump(mode="json"),
                "reflection": event.model_dump(
                    mode="json",
                    include={
                        "type",
                        "usage",
                        "reflection_skip_reason",
                        "reflection_error",
                        "reflection_mutation_applied",
                        "reflection_duration_ms",
                    },
                    exclude_none=True,
                ),
            }
        records, blocked = engine.ledger.view()
        context = render(records, conflicts=blocked)
        return {
            "context": context.content if context else "",
            "records": [
                {
                    "version": record.version,
                    "fact": record.fact.model_dump(mode="json"),
                    "sources": list(record.sources),
                }
                for record in engine.ledger.records()
            ],
            "conflicts": [list(key) for key in sorted(engine.ledger.conflicts())],
            "run_ids": run_ids,
            "runs": runs,
        }
    finally:
        await manager.close()
        await parents.close()
