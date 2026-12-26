"""外部计数、模型声明和持久化状态分别核对。"""

from __future__ import annotations

import pytest

from app.agent.runtime import AgentRuntime
from tests.offline.checkpoint.test_operation_recovery import (
    USER,
    _count,
    _execute,
    _rows,
    _setup,
    _start,
    _write,
)
from tests.offline.run.test_run_manager import fake_registry, model_response


@pytest.mark.parametrize("case", ["replayed", "no_retry", "alternative", "confirmed"])
async def test_recovery_hides_unverified_success_across_events_and_history(
    tmp_path, case
):
    store, tools, executor = await _setup(tmp_path, fault="error")
    await _start(store, "old")
    if case == "confirmed":
        assert (await _execute(store, executor, "old", _write("first"))).success
    elif case != "alternative":
        assert not (await _execute(store, executor, "old", _count("original"))).success
    await store.interrupt("old")

    draft = "Recorded item-42 successfully."
    responses = []
    if case in {"replayed", "alternative"}:
        responses.append(
            model_response(content=draft, tool_calls=(_count("changed-id"),))
        )
    responses.append(model_response(content=draft))
    models, _ = fake_registry(responses)
    runtime = AgentRuntime(models, tools, provider="fake", checkpoint_store=store)
    events = [
        event
        async for event in runtime.run_stream(
            USER.content, conversation_id="c", recovery_run_id="old"
        )
    ]
    result = next(event.result for event in events if event.result)
    assert result.ok
    if case == "confirmed":
        assert result.learnable and not result.recovery_pending
        assert _rows(tmp_path) == ["report.txt"]
        return
    assert _rows(tmp_path) == ([] if case == "alternative" else ["item-42"])
    assert result.recovery_pending and not result.learnable
    assert "待核实" in result.content
    assert draft not in result.model_dump_json()
    assert all(draft not in event.model_dump_json() for event in events)
