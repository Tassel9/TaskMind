"""Desktop authorization, persistence and the actual model request trace."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.agent.events import AgentEventType, InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.context import ContextManager, ContextSettings
from app.context.desktop import BudgetConflict, DesktopContextBudget
from app.context.elastic import BudgetMode
from app.tools import ToolRegistry
from tests.offline.agent.test_agent_runtime import fake_registry, model_response
from tests.offline.server.test_agent_server import (
    _require_result,
    _rpc_call,
    make_app,  # noqa: F401
)

HEADERS = {"origin": "null", "X-TaskMind-Desktop": "c" * 64}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONTEXT_BUDGET_MODE", raising=False)
    monkeypatch.setenv("CONTEXT_BUDGET_TRACE", "true")


def test_authorized_modes_persist_and_drive_trace(make_app):  # noqa: F811
    app, _, _ = make_app()
    app.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
    with TestClient(app, client=("127.0.0.1", 10032)) as client:
        with client.websocket_connect("/rpc") as ws:
            assert "error" in _rpc_call(ws, 1, "contextBudget.get")[0]
            change = {"mode": "base", "expected_revision": 0}
            assert "error" in _rpc_call(ws, 2, "contextBudget.update", change)[0]
        with client.websocket_connect("/rpc", headers=HEADERS) as ws:

            def call(method, **params):
                return _require_result(_rpc_call(ws, 1, method, params)[0])

            assert call("contextBudget.get") == dict(
                mode="watermark", source="default", revision=0, trace=True
            )
            for invalid in (
                {"mode": "x", "expected_revision": 0},
                {**change, "expected_revision": False},
                {**change, "expected_revision": 1},
                {**change, "extra": True},
                {"mode": "base"},
            ):
                assert "error" in _rpc_call(ws, 3, "contextBudget.update", invalid)[0]
            for revision, mode in enumerate(BudgetMode):
                updated = call(
                    "contextBudget.update", mode=mode.value, expected_revision=revision
                )
                assert updated == dict(
                    mode=mode.value, revision=revision + 1, source="desktop", trace=True
                )
                cid = call("conversation.create")["conversation"]["id"]
                rid = call(
                    "conversation.send", conversation_id=cid, content="测试当前额度"
                )["run"]["id"]
                trace = call("trace.get", run_id=rid)
                (start,) = [e for e in trace["events"] if e["type"] == "model_started"]
                assert start["tool_budget_allocation"]["mode"] == mode.value
            assert "error" in _rpc_call(ws, 4, "contextBudget.update", change)[0]

    second, _, _ = make_app()
    second.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
    with TestClient(second, client=("127.0.0.1", 10032)) as client:
        with client.websocket_connect("/rpc", headers=HEADERS) as ws:
            assert _require_result(_rpc_call(ws, 1, "contextBudget.get")[0]) == updated


async def test_concurrent_runs_pin_policy_until_completion(tmp_path):
    settings = ContextSettings(_env_file=None)
    store = DesktopContextBudget(tmp_path / "app.db", settings)
    manager = ContextManager(context_settings=settings, desktop_budget=store)
    registry, _ = fake_registry([model_response(content="完成") for _ in range(2)])
    runtime = AgentRuntime(
        registry, ToolRegistry(), provider="fake", context_manager=manager
    )
    ready = asyncio.Event()
    proceed = asyncio.Event()

    class Paused(InMemoryEventHandler):
        async def emit(self, event):
            await super().emit(event)
            if event.type == AgentEventType.AGENT_STARTED:
                ready.set()
                await asyncio.wait_for(proceed.wait(), 5)

    prior, next_run = Paused(), InMemoryEventHandler()
    task = asyncio.create_task(runtime.run("运行甲", event_handler=prior))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        await store.update(BudgetMode.EMA, 0, lambda: True)
        assert (await runtime.run("运行乙", event_handler=next_run)).ok
    finally:
        proceed.set()
        assert (await task).ok
    for handler, mode in ((prior, BudgetMode.WATERMARK), (next_run, BudgetMode.EMA)):
        (event,) = [e for e in handler.events if e.type == AgentEventType.MODEL_STARTED]
        assert event.tool_budget_allocation.mode == mode
    assert manager.budget_mode == BudgetMode.EMA


async def test_db_isolation_environment_and_lost_session(tmp_path, monkeypatch):
    path = tmp_path / "local.db"
    settings = ContextSettings(_env_file=None)
    store = DesktopContextBudget(path, settings)
    assert ContextManager(context_settings=settings).budget_mode == BudgetMode.BASE
    with pytest.raises(BudgetConflict):
        await store.update(BudgetMode.EMA, 0, lambda: False)
    assert DesktopContextBudget(path, settings).snapshot()["revision"] == 0
    await store.update(BudgetMode.DYNAMIC, 0, lambda: True)
    assert DesktopContextBudget(tmp_path / "other.db", settings).mode == "watermark"
    monkeypatch.setenv("CONTEXT_BUDGET_MODE", "base")
    explicit = DesktopContextBudget(path, ContextSettings(_env_file=None))
    assert explicit.mode == BudgetMode.BASE
    assert explicit.snapshot()["source"] == "environment"
    with pytest.raises(BudgetConflict):
        await explicit.update(BudgetMode.EMA, 0, lambda: True)
    monkeypatch.delenv("CONTEXT_BUDGET_MODE")
    assert DesktopContextBudget(path, ContextSettings(_env_file=None)).mode == "dynamic"
    env_file = tmp_path / ".env"
    env_file.write_text("CONTEXT_BUDGET_MODE=shared", encoding="utf8")
    assert (
        DesktopContextBudget(path, ContextSettings(_env_file=env_file)).mode == "shared"
    )
