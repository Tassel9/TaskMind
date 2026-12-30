"""Issue 7. Real process exit, SQLite restart and injected provider usage receipts.

Run from backend with python -m pytest -sv tests/eval/issue7_recovery.py.
No network, model account or existing user workspace is needed.
"""

import asyncio
import multiprocessing
import os
import sqlite3
import time

import pytest

from app.checkpoint import SQLiteCheckpointStore
from app.run import RunManager, RunStatus, SQLiteRunStore
from app.run.ownership import DatabaseOwner
from tests.offline.run.test_run_manager import CountingTool, model_response
from tests.offline.run.test_shared_budget import COUNT, MAIN, SUMMARY, requests, runtime


class RecordedTool(CountingTool):
    def __init__(self, path):
        super().__init__()
        self.path = path

    async def execute(self, arguments):
        with self.path.open("a", encoding="utf8") as stream:
            print("dispatch", file=stream)
        return await super().execute(arguments)


def _old_host(path, pause):
    async def run():
        owner = DatabaseOwner(path)
        owner.acquire()
        store = SQLiteCheckpointStore(path)
        await store.initialize()
        tool = RecordedTool(path.with_suffix(".calls"))
        agent, adapter = runtime([], tool, store=store, calls=3)
        manager = RunManager(SQLiteRunStore(path), store, agent, database_owner=owner)
        await manager.initialize()
        attempts = 0

        async def complete(request):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return model_response(tool_calls=(COUNT,), usage=MAIN)
            assert attempts == 2 and tool.executions == 1
            # An outstanding model call prevents graceful completion.
            await asyncio.sleep(pause)
            os._exit(73)

        adapter.complete = complete
        old, _ = await manager.start("offline fixture", conversation_id="issue7")
        await manager.wait(old)
        raise AssertionError("expected abrupt worker exit")

    asyncio.run(run())


@pytest.mark.parametrize("order", ["old-first", "old-last"])
async def test_restart_with_late_usage(tmp_path, order):
    path = tmp_path / "recovery.db"
    pause = 60 if order == "old-first" else 0
    worker = multiprocessing.get_context("spawn").Process(
        target=_old_host, args=(path, pause)
    )
    started = time.monotonic()
    worker.start()
    try:
        await asyncio.to_thread(worker.join, pause + 45)
        assert worker.exitcode == 73
        assert time.monotonic() - started >= pause
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join(timeout=5)

    owner = DatabaseOwner(path)
    owner.acquire()
    try:
        await _resume(path, owner, order, pause)
    finally:
        owner.release()


async def _resume(path, owner, order, pause):
    store = SQLiteCheckpointStore(path)
    await store.initialize()
    with sqlite3.connect(path) as db:
        [(reservation,)] = db.execute(
            "SELECT request_id FROM model_requests WHERE settled_at IS NULL"
        ).fetchall()
    tool = RecordedTool(path.with_suffix(".calls"))
    agent, adapter = runtime([], tool, store=store, calls=3)
    invoked, release = asyncio.Event(), asyncio.Event()
    dispatched = 0

    async def complete(request):
        nonlocal dispatched
        dispatched += 1
        invoked.set()
        await release.wait()
        return model_response(content="new response", usage=SUMMARY)

    adapter.complete = complete
    manager = RunManager(SQLiteRunStore(path), store, agent, database_owner=owner)
    (interrupted,) = await manager.initialize()
    assert interrupted.status is RunStatus.INTERRUPTED
    old = interrupted.id
    assert requests(store) == [
        (old, old, old, "main", 240),
        (old, old, old, "main", None),
    ]
    late = SQLiteCheckpointStore(path)
    await late.initialize()

    async def deliver():
        # Inject only the bill via the production receipt API, never edit SQL.
        await late.model_requests.settle(reservation, MAIN, 240)

    new, _ = await manager.recover(old)
    try:
        await asyncio.wait_for(invoked.wait(), timeout=15)
        pending = await store.model_requests.snapshot_for_trace(new)
        assert (pending.calls, pending.tokens, pending.unknown) == (3, 240, 2)
        if order == "old-first":
            await deliver()
    finally:
        release.set()
    assert (await asyncio.wait_for(manager.wait(new), 15)).status is RunStatus.COMPLETED
    if order == "old-last":
        pending = await store.model_requests.snapshot_for_trace(new)
        assert (pending.calls, pending.tokens, pending.unknown) == (3, 350, 1)
        await deliver()
    with pytest.raises(ValueError, match="already settled"):
        await deliver()
    assert requests(store) == [
        (old, old, old, "main", 240),
        (old, old, old, "main", 240),
        (old, new, new, "main", 110),
    ]
    assert manager.result(new).final_message.content == "new response"
    assert dispatched == 1
    assert tool.executions == 0
    assert tool.path.read_text(encoding="utf8").splitlines() == ["dispatch"]
    for rid in (old, new):
        totals = await store.model_requests.snapshot_for_trace(rid)
        assert (totals.calls, totals.tokens, totals.unknown) == (3, 590, 0)
    print(
        f"order={order} pending_seconds={pause} requests={totals.calls} "
        f"tokens={totals.tokens} unknown={totals.unknown} "
        f"tool_dispatches=1 after_restart={tool.executions} duplicate_bill=rejected"
    )
