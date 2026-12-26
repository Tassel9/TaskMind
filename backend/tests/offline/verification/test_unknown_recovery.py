"""外部计数、模型声明和持久化状态分别核对。"""

from __future__ import annotations

import sqlite3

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


@pytest.mark.parametrize(
    "case",
    ["immediate", "paused_after_upgrade", "paused_before_upgrade", "legacy_confirmed"],
)
async def test_legacy_pending_without_model_replay(tmp_path, case):
    store, tools, executor = await _setup(tmp_path)
    await _start(store, "old")
    if case == "legacy_confirmed":
        assert (await _execute(store, executor, "old", _count("ok"))).success
    else:
        await store.before_tools("old", step=1, tool_calls=[_count("lost")])
    await store.interrupt("old")
    parent = "old"
    if case == "paused_before_upgrade":
        await _start(store, "paused", "old")
        await store.interrupt("paused")
        parent = "paused"

    # 模拟升级前的数据库，只有原始批次和旧 Run 关联，没有逐项操作记录。
    with sqlite3.connect(store.database_path) as db:
        db.execute("DELETE FROM tool_operations")
        db.execute("DELETE FROM run_operation_scopes")
        if case == "paused_before_upgrade":
            db.execute("CREATE TABLE runs (run_id TEXT, recovered_from_run_id TEXT)")
            db.execute("INSERT INTO runs VALUES ('paused', 'old')")
    if case == "paused_after_upgrade":
        await _start(store, "paused", "old")
        await store.interrupt("paused")
        parent = "paused"

    draft = "Recorded item-42 successfully."
    models, _ = fake_registry([model_response(content=draft)])
    runtime = AgentRuntime(models, tools, provider="fake", checkpoint_store=store)
    events = [
        event
        async for event in runtime.run_stream(
            USER.content, conversation_id="c", recovery_run_id=parent
        )
    ]
    result = next(event.result for event in events if event.result)
    assert result.ok and not result.tool_calls
    assert not await store.operations(result.run_id)
    if case == "legacy_confirmed":
        assert result.learnable and not result.recovery_pending
        assert result.content == draft
        assert _rows(tmp_path) == ["item-42"]
        return
    assert result.recovery_pending and not result.learnable
    assert "待核实" in result.content
    assert all(draft not in event.model_dump_json() for event in events)
    assert _rows(tmp_path) == []
