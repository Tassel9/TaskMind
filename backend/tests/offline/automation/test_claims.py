"""用真实 SQLite、独立进程和模拟推理检验时点认领与中断恢复。"""

import asyncio
import multiprocessing
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.agent.result import AgentResult, AgentStopReason
from app.automation.models import AutomationStatus, Schedule, ScheduleKind
from app.automation.scheduler import AutomationScheduler
from app.automation.store import SQLiteAutomationStore
from app.checkpoint import SQLiteCheckpointStore
from app.conversation.service import ConversationService
from app.conversation.store import SQLiteConversationStore
from app.models.types import Message, MessageRole
from app.run import RunManager, RunStatus, SQLiteRunStore
from app.run.ownership import DatabaseOwner
from app.trace import SQLiteTraceStore


class Runtime:
    def __init__(self):
        self.calls = []

    async def run_stream(self, content, *, run_id, **kwargs):
        self.calls.append(run_id)
        reply = Message(role=MessageRole.ASSISTANT, content="done")
        yield SimpleNamespace(
            result=AgentResult(
                run_id=run_id,
                messages=(Message(role=MessageRole.USER, content=content), reply),
                final_message=reply,
                stop_reason=AgentStopReason.FINAL_ANSWER,
            )
        )


async def _setup(path, owner=None):
    checkpoints = SQLiteCheckpointStore(path)
    conversations = SQLiteConversationStore(path)
    trace = SQLiteTraceStore(path)
    store = SQLiteAutomationStore(path)
    for table in (checkpoints, conversations, trace, store):
        await table.initialize()
    runs, runtime = SQLiteRunStore(path), Runtime()
    manager = RunManager(runs, checkpoints, runtime, database_owner=owner)
    await manager.initialize()
    scheduler = AutomationScheduler(
        store, ConversationService(conversations, manager, trace), database_owner=owner
    )
    return runs, manager, store, scheduler, runtime


async def _plan(store, kind=ScheduleKind.ONCE):
    due = datetime.now(UTC) - timedelta(minutes=5)
    return await store.create(
        title="synthetic",
        prompt="check",
        conversation_id=None,
        schedule=Schedule(kind=kind, run_at=due, interval_seconds=3600),
        next_run_at=due,
    )


def _crash(path, key, stage):
    """在指定事务已经持久化后直接退出，跳过 finally 和应用清理。"""

    async def dispatch():
        owner = DatabaseOwner(path)
        owner.acquire()
        runs, manager, store, scheduler, _ = await _setup(path, owner)
        if stage == "claimed":
            claim = store.claim

            async def after_claim(*args):
                assert await claim(*args)
                os._exit(73)

            store.claim = after_claim
        elif stage == "created":
            create = runs.create

            async def after_create(**kwargs):
                await create(**kwargs)
                os._exit(73)

            runs.create = after_create
        elif stage == "started":
            mark_started = runs.mark_started

            async def after_start(run_id):
                await mark_started(run_id)
                os._exit(73)

            runs.mark_started = after_start
        elif stage == "entered":
            enter = runs.enter_automation

            async def after_enter(*args):
                await enter(*args)
                os._exit(73)

            runs.enter_automation = after_enter
        else:

            async def before_callback(key, *, last_run_id, **kwargs):
                assert (await manager.wait(last_run_id)).status is RunStatus.COMPLETED
                os._exit(73)

            store.mark_triggered = before_callback
        await scheduler._trigger(key)

    asyncio.run(dispatch())


@pytest.mark.parametrize(
    "stage, kind",
    [
        ("claimed", ScheduleKind.ONCE),
        ("created", ScheduleKind.ONCE),
        ("created", ScheduleKind.INTERVAL),
        ("started", ScheduleKind.ONCE),
        ("entered", ScheduleKind.ONCE),
        ("before_callback", ScheduleKind.ONCE),
    ],
)
async def test_process_exit_then_reopen(tmp_path, stage, kind):
    path = tmp_path / "schedule.db"
    store = SQLiteAutomationStore(path)
    await store.initialize()
    plan = await _plan(store, kind)
    worker = multiprocessing.get_context("spawn").Process(
        target=_crash, args=(path, plan.id, stage)
    )
    worker.start()
    try:
        await asyncio.to_thread(worker.join, 30)
        assert worker.exitcode == 73
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join()

    before = await SQLiteRunStore(path).list_runs()
    assert len(before) == int(stage != "claimed")
    owner = DatabaseOwner(path)
    owner.acquire()
    try:
        runs, _, store, scheduler, runtime = await _setup(path, owner)
        await scheduler.start()
        try:
            async with asyncio.timeout(5):
                while True:
                    state = await store.require(plan.id)
                    if state.status is AutomationStatus.COMPLETED:
                        break
                    if state.last_run_id and state.next_run_at:
                        assert state.next_run_at > datetime.now(UTC)
                        break
                    await asyncio.sleep(0.01)
        finally:
            await scheduler.shutdown()
        (run,) = await runs.list_runs()
        if stage == "entered":
            assert run.status is RunStatus.FAILED
            assert "outcome unknown" in run.error
        else:
            assert run.status is RunStatus.COMPLETED
        assert run.source_id == plan.id and run.scheduled_for == plan.next_run_at
        assert run.id == state.last_run_id
        if before:
            assert run.id == before[0].id
        replay = stage not in {"before_callback", "entered"}
        assert runtime.calls == ([run.id] if replay else [])
        assert await store.reopen_claims() == set()
    finally:
        owner.release()


async def test_delayed_callback_cannot_consume_next_occurrence(tmp_path):
    path = tmp_path / "schedule.db"
    runs, _, store, scheduler, runtime = await _setup(path)
    plan = await _plan(store, ScheduleKind.INTERVAL)
    callback = scheduler._job_func(plan.id, plan.next_run_at)
    other = SQLiteAutomationStore(path)
    first, second = await asyncio.gather(
        store.claim(plan.id, plan.next_run_at),
        other.claim(plan.id, plan.next_run_at),
    )
    assert bool(first) != bool(second)
    assert await store.reopen_claims() == {(plan.id, plan.next_run_at)}
    try:
        await callback()
        following = (await store.require(plan.id)).next_run_at
        await callback()
        assert (await store.require(plan.id)).next_run_at == following
        (run,) = await runs.list_runs()
        assert runtime.calls == [run.id]
        assert run.scheduled_for == plan.next_run_at
    finally:
        await scheduler.shutdown()


@pytest.mark.parametrize("action", ["cancel", "pause", "pause-resume"])
async def test_revocation_between_claim_and_create(tmp_path, action):
    runs, _, store, scheduler, runtime = await _setup(tmp_path / "schedule.db")
    plan = await _plan(store)
    service = scheduler._conversation_service
    dispatch = service.dispatch

    async def intercepted(**kwargs):
        service.dispatch = dispatch
        if action == "cancel":
            await scheduler.cancel(plan.id)
        else:
            await scheduler.pause(plan.id)
            if action == "pause-resume":
                await scheduler.resume(plan.id)
        return await dispatch(**kwargs)

    service.dispatch = intercepted
    try:
        await scheduler._trigger(plan.id)
        assert runtime.calls == [] and await runs.list_runs() == ()
        if action == "cancel":
            assert (await store.require(plan.id)).status is AutomationStatus.CANCELLED
            return
        if action == "pause":
            await scheduler.resume(plan.id)
        await scheduler._trigger(plan.id)
        (run,) = await runs.list_runs()
        assert run.status is RunStatus.COMPLETED
        assert runtime.calls == [run.id]
        assert run.scheduled_for == plan.next_run_at
    finally:
        await scheduler.shutdown()


async def test_pause_resume_while_callback_is_live(tmp_path):
    runs, _, store, scheduler, runtime = await _setup(tmp_path / "schedule.db")
    await scheduler.start()
    service = scheduler._conversation_service
    dispatch = service.dispatch

    async def intercepted(**kwargs):
        service.dispatch = dispatch
        key = kwargs["trigger"].automation_id
        await scheduler.pause(key)
        await scheduler.resume(key)
        await asyncio.sleep(0.05)  # 让新 job 在旧 dispatch 尚未退出时到达。
        return await dispatch(**kwargs)

    service.dispatch = intercepted
    try:
        due = datetime.now(UTC)
        plan = await scheduler.create_automation(
            title="schedule",
            prompt="check",
            conversation_id=None,
            schedule=Schedule(kind=ScheduleKind.ONCE, run_at=due),
            next_run_at=due,
        )
        async with asyncio.timeout(5):
            while (
                await store.require(plan.id)
            ).status is not AutomationStatus.COMPLETED:
                await asyncio.sleep(0.01)
        (run,) = await runs.list_runs()
        assert runtime.calls == [run.id] and run.scheduled_for == due
    finally:
        await scheduler.shutdown()


async def test_cancel_after_runtime_before_completion(tmp_path):
    runs, _, store, scheduler, runtime = await _setup(tmp_path / "schedule.db")
    plan = await _plan(store)
    service = scheduler._conversation_service
    dispatch = service.dispatch

    async def stop_after_runtime(**kwargs):
        result = await dispatch(**kwargs)
        await scheduler.cancel(plan.id)
        return result

    service.dispatch = stop_after_runtime
    try:
        await scheduler._trigger(plan.id)
        (run,) = await runs.list_runs()
        state = await store.require(plan.id)
        assert state.status is AutomationStatus.CANCELLED
        assert state.last_run_id == run.id and runtime.calls == [run.id]
    finally:
        await scheduler.shutdown()
