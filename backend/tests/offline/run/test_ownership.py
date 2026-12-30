"""执行权与完整恢复。只操作 pytest 临时目录。"""

import asyncio
from types import SimpleNamespace

import pytest

from app.agent.result import AgentResult, AgentStopReason
from app.approval import ApprovalRequestStatus, SQLiteApprovalStore
from app.checkpoint import CheckpointStatus, SQLiteCheckpointStore
from app.models.types import Message, MessageRole
from app.run import RunManager, RunStatus, SQLiteRunStore
from app.run.ownership import DatabaseInUseError, DatabaseOwner


async def _approval(approvals, run_id):
    return await approvals.create(
        run_id=run_id,
        conversation_id="c",
        tool_name="read",
        tool_call_id=run_id,
        arguments={},
        reason="test",
    )


async def test_complete_recovery_and_approval_scan(tmp_path):
    path = tmp_path / "runs.db"
    runs = SQLiteRunStore(path)
    checkpoints = SQLiteCheckpointStore(path)
    approvals = SQLiteApprovalStore(path)
    for store in (runs, checkpoints, approvals):
        await store.initialize()
    ids = []
    for _ in range(41):
        ids.append((await runs.create()).id)
        started = await runs.create()
        await runs.mark_started(started.id)
        ids.append(started.id)
    assert len(await runs.list_runs()) == 20
    assert await runs.active_run_ids() == set(ids)
    live = [await _approval(approvals, rid) for rid in ids[:2]]
    await _approval(approvals, "orphan")
    assert await approvals.reconcile_orphans(await runs.active_run_ids()) == 1
    for item in live:
        assert (await approvals.get(item.id)).status is ApprovalRequestStatus.PENDING

    manager = RunManager(runs, checkpoints, None)
    fixed = await manager.initialize()
    assert {run.id for run in fixed} == set(ids)
    assert all(run.status is RunStatus.FAILED for run in fixed)
    assert await manager.reconcile() == ()
    assert not await runs.active_run_ids()
    assert await approvals.reconcile_orphans(await runs.active_run_ids()) == 2


async def test_competing_recovery_preserves_live_run_and_checkpoint(tmp_path):
    path = tmp_path / "runs.db"
    runs = SQLiteRunStore(path)
    checkpoints = SQLiteCheckpointStore(path)
    approvals = SQLiteApprovalStore(path)
    await checkpoints.initialize()
    await approvals.initialize()
    ready = asyncio.Event()

    class BlockingRuntime:
        async def run_stream(self, content, *, run_id, **kwargs):
            await checkpoints.start(
                run_id,
                conversation_id="c",
                user_message=Message(role=MessageRole.USER, content=content),
            )
            ready.set()
            await asyncio.Event().wait()
            yield

    first = RunManager(runs, checkpoints, BlockingRuntime())
    await first.initialize()
    key, _ = await first.start("active", conversation_id="c")
    try:
        await asyncio.wait_for(ready.wait(), 5)
        approval = await _approval(approvals, key)
        with pytest.raises(DatabaseInUseError):
            DatabaseOwner(path).acquire()
        second = RunManager(SQLiteRunStore(path), SQLiteCheckpointStore(path), None)
        assert await second.initialize() == ()
        with pytest.raises(DatabaseInUseError):
            await second.cancel(key)
        with pytest.raises(DatabaseInUseError):
            await second.interrupt(key)
        assert await first.reconcile() == ()
        assert (await runs.require(key)).status is RunStatus.RUNNING
        assert (await checkpoints.get(key)).status is CheckpointStatus.RUNNING
        assert await approvals.reconcile_orphans(await runs.active_run_ids()) == 0
        assert await approvals.get(approval.id) == approval
    finally:
        await first.cancel(key)


async def test_owner_release_and_stale_manager(tmp_path):
    path = tmp_path / "sub" / "runs.db"
    owner, other = (
        DatabaseOwner(path),
        DatabaseOwner(path.parent / ".." / "sub" / path.name),
    )
    owner.acquire()
    try:
        with pytest.raises(DatabaseInUseError):
            other.acquire()
        manager = RunManager(SQLiteRunStore(path), None, None, database_owner=owner)
        assert await manager.initialize() == ()
        with pytest.raises(DatabaseInUseError):
            await RunManager(SQLiteRunStore(path), None, None).start("unowned")
    finally:
        owner.release()
        owner.release()
    other.acquire()
    try:
        with pytest.raises(RuntimeError, match="ownership"):
            await manager.start("stale")
        assert not await SQLiteRunStore(path).active_run_ids()
    finally:
        other.release()


def test_hardlinked_database_cannot_acquire_two_sidecars(tmp_path):
    path = tmp_path / "runs.db"
    path.touch()
    owner = DatabaseOwner(path)
    owner.acquire()
    try:
        alias = tmp_path / "other.db"
        alias.hardlink_to(path)
        with pytest.raises(DatabaseInUseError, match="硬链接"):
            DatabaseOwner(alias).acquire()
    finally:
        owner.release()


async def test_stop_waits_for_registered_task_and_handles_terminal_race(tmp_path):
    path = tmp_path / "runs.db"
    runs = SQLiteRunStore(path)
    pause_start = asyncio.Event()
    allow_registration = asyncio.Event()
    finish = asyncio.Event()

    class Runtime:
        async def run_stream(self, content, *, run_id, **kwargs):
            await finish.wait()
            reply = Message(role=MessageRole.ASSISTANT, content="done")
            yield SimpleNamespace(
                result=AgentResult(
                    run_id=run_id,
                    final_message=reply,
                    messages=(reply,),
                    stop_reason=AgentStopReason.FINAL_ANSWER,
                )
            )

    manager = RunManager(runs, None, Runtime())
    await manager.initialize()
    original_start = runs.mark_started
    original_require = runs.require

    async def paused(run_id):
        await original_start(run_id)
        pause_start.set()
        await allow_registration.wait()

    async def complete_first(run_id):
        # Finish while interrupt still holds a stale RUNNING snapshot.
        runs.require = original_require
        observed = await original_require(run_id)
        finish.set()
        await task
        return observed

    runs.mark_started = paused
    starting = asyncio.create_task(manager.start("test"))
    await asyncio.wait_for(pause_start.wait(), 5)
    stopping = asyncio.create_task(manager.stop_accepting())
    await asyncio.sleep(0)
    assert not stopping.done()
    with pytest.raises(RuntimeError, match="shutting down"):
        await manager.start("late")
    allow_registration.set()
    await asyncio.wait_for(stopping, 5)
    key, task = await starting
    assert key in manager.active_run_ids
    runs.require = complete_first
    terminal = await manager.interrupt(key)
    assert terminal.status is RunStatus.COMPLETED
    assert not manager.active_run_ids
