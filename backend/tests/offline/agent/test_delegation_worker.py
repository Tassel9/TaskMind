"""Exercise the durable scheduler with real SQLite and gated, offline inference."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from app.delegation import Supervisor
from app.delegation.store import Store


class Gate:
    """Pause an attempt after its reservation until the test allows commit."""

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def infer(self, entry, work):
        self.started.set()
        await self.release.wait()
        return "answer", {}

    async def wait(self):
        await asyncio.wait_for(self.started.wait(), timeout=5)


@asynccontextmanager
async def worker(path, infer=None):
    supervisor = Supervisor(path, Mock())
    supervisor._infer = AsyncMock(side_effect=infer, return_value=("recovered", {}))
    await supervisor.start()
    try:
        yield supervisor
    finally:
        await supervisor.close()


async def test_close_requeues_running_job_for_new_worker(tmp_path):
    path = tmp_path / "restart.sqlite"
    gate = Gate()
    async with worker(path, gate.infer) as first:
        job = (await first.spawn("owner", "parent", "work"))["job_id"]
        await gate.wait()
        attempt = await first.wait("owner", job, timeout=0)
    assert first.store.fetch("owner", job)["status"] == "queued"
    assert not first.store.inbox("owner", 0, 10)

    async with worker(path) as second:
        done = await second.wait("owner", job, timeout=5)
        assert done["run_id"] != attempt["run_id"]
        assert done["attempts"] == 2
        assert done["status"] == "completed" and done["output"] == "recovered"
        second._infer.assert_awaited_once()
        assert [r["job_id"] for r in await second.inbox("owner")] == [job]


async def test_wait_timeout_leaves_worker_running(tmp_path):
    gate = Gate()
    async with worker(tmp_path / "wait.sqlite", gate.infer) as host:
        job = (await host.spawn("owner", "parent", "work"))["job_id"]
        await gate.wait()
        running = await host.wait("owner", job, timeout=0.01)
        assert running["status"] == "running"
        assert not await host.inbox("owner")
        gate.release.set()
        done = await host.wait("owner", job, timeout=5)
        assert done["run_id"] == running["run_id"]
        assert done["status"] == "completed" and done["output"] == "answer"
        host._infer.assert_awaited_once()


async def test_fifo_within_session_and_parallelism_across_sessions(tmp_path):
    gate = Gate()
    history = {}

    async def infer(entry, work):
        task = work["task"]
        history[task] = work["history"]
        if task == "first":
            return await gate.infer(entry, work)
        return task + "-done", {}

    async with worker(tmp_path / "parallel.sqlite", infer) as host:
        first = await host.spawn("owner", "parent", "first")
        await gate.wait()
        second = await host.spawn(
            "owner", "parent", "second", session_id=first["session_id"]
        )
        other = await host.spawn("owner", "parent", "other")
        parallel = await host.wait("owner", other["job_id"], timeout=5)
        assert parallel["output"] == "other-done"
        pending = await host.wait("owner", second["job_id"], timeout=0)
        assert pending["status"] == "queued" and pending["attempts"] == 0
        assert history == {"first": [], "other": []}
        gate.release.set()
        done = await host.wait("owner", second["job_id"], timeout=5)
        assert done["output"] == "second-done"
        assert history["second"] == [("first", "answer")]
        assert host._infer.await_count == 3


async def test_target_stopped_during_inference_rejects_whole_delivery(tmp_path):
    gate = Gate()
    async with worker(tmp_path / "target.sqlite", gate.infer) as host:
        sid = (await host.open_session("owner", "parent"))["session_id"]
        sent = await host.spawn("owner", "parent", "work", deliver_to=sid)
        await gate.wait()
        await host.cancel("owner", sid)
        gate.release.set()
        failed = await host.wait("owner", sent["job_id"], timeout=5)
        assert failed["status"] == "failed"
        assert failed["error"] == "peer_delivery_rejected"
        assert failed["output"] is None and "delivered_to" not in failed
        (receipt,) = await host.inbox("owner")
        assert receipt["job_id"] == sent["job_id"]
        assert receipt["status"] == "failed" and receipt["output"] is None
        with host.store.tx(write=False) as db:
            assert not db.execute("SELECT 1 FROM inbox WHERE sid=?", (sid,)).fetchone()


async def test_job_reservation_budget_survives_restarts(tmp_path):
    path = tmp_path / "budget.sqlite"
    for attempt in range(1, 5):
        gate = Gate()
        async with worker(path, gate.infer) as host:
            if attempt == 1:
                job = (await host.spawn("owner", "parent", "work"))["job_id"]
            await gate.wait()
            running = await host.wait("owner", job, timeout=0)
            assert running["attempts"] == attempt
            host._infer.assert_awaited_once()

    async with worker(path) as host:
        failed = await host.wait("owner", job, timeout=5)
        assert failed["status"] == "failed" and failed["output"] is None
        host._infer.assert_not_awaited()
        assert [r["status"] for r in await host.inbox("owner")] == ["failed"]
        with host.store.tx(write=False) as db:
            assert (
                db.execute(
                    "SELECT reservations FROM background WHERE job=?", (job,)
                ).fetchone()[0]
                == 4
            )


async def test_expired_lease_cannot_commit_or_release_replacement(tmp_path):
    path = tmp_path / "lease.sqlite"
    store = Store(path)
    store.initialize()
    job = store.submit("owner", "parent", "r1", "work", None, background=True)["job_id"]
    old, _ = store.claim("owner", job, lease_seconds=0)
    run = old["run_id"]
    assert not store.renew(job, run, 15)
    assert not store.reserve(job, run)
    with pytest.raises(RuntimeError, match="no longer current"):
        store.finish(job, run, "late", {})

    gate = Gate()
    async with worker(path, gate.infer) as host:
        await gate.wait()
        with pytest.raises(RuntimeError, match="no longer current"):
            store.finish(job, run, "stale", {})
        store.release(job, run)
        current = await host.wait("owner", job, timeout=0)
        assert current["status"] == "running" and current["run_id"] != run
        assert not await host.inbox("owner")
        gate.release.set()
        done = await host.wait("owner", job, timeout=5)
        assert done["run_id"] == current["run_id"]
        assert [r["output"] for r in await host.inbox("owner")] == ["answer"]
