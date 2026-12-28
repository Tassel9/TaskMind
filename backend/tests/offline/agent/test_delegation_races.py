"""Regression cases for parent cancellation, lease recovery and delegate races."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.delegation import Supervisor
from app.delegation.store import Store


@pytest.fixture
def store(tmp_path: Path) -> Store:
    ledger = Store(tmp_path / "children.sqlite")
    ledger.initialize()
    return ledger


def test_stopped_parent_cannot_send_late_input(store: Store):
    sid = store.open("owner", "origin", "open")["session_id"]
    store.stop_parent("old")
    for delivery in ("queue", "steer"):
        with pytest.raises(PermissionError):
            store.send("owner", "old", sid, "late", delivery, "late-" + delivery)
    accepted = store.send("owner", "new", sid, "allowed", "queue", "msg")
    assert accepted["status"] == "accepted"


@pytest.mark.parametrize("delivery", ["queue", "steer"])
def test_cancel_parent_discards_only_its_pending_messages(store: Store, delivery):
    sid = store.open("owner", "origin", "open")["session_id"]
    store.send("owner", "old", sid, "old-bound", delivery, "m")
    a = store.submit("owner", "old", "start", "initial", sid)
    run, work = store.claim("owner", a["job_id"])
    assert "old-bound" in work["task"]
    store.send("owner", "old", sid, "old-pending", delivery, "m2")
    store.send("owner", "other", sid, "keep-me", "queue", "m")
    assert store.stop_parent("old") == [a["job_id"]]
    with pytest.raises(RuntimeError):
        store.finish(a["job_id"], run["run_id"], "late", {}, cursor=work["cursor"])
    b = store.submit("owner", "other", "next", "next", sid)
    _, new = store.claim("owner", b["job_id"])
    assert "old-bound" not in new["task"] and "old-pending" not in new["task"]
    assert new["task"].count("keep-me") == 1
    assert not new["history"]


@pytest.mark.parametrize("reclaim", ["restart", "lease_expiry"])
def test_retry_keeps_original_queue_boundary(store: Store, reclaim):
    sid = store.open("owner", "parent", "open")["session_id"]
    store.send("owner", "parent", sid, "initial-note", "queue", "m0")
    a = store.submit("owner", "parent", "start", "original", sid, background=True)
    jid = a["job_id"]
    previous, first = store.claim("owner", jid, lease_seconds=30)
    assert first["task"].count("initial-note") == 1
    store.send("owner", "parent", sid, "next-only", "queue", "m1")
    store.send("owner", "parent", sid, "urgent", "steer", "m2")
    if reclaim == "restart":
        store.release(jid, previous["run_id"])
    else:
        with store.tx() as db:
            db.execute("UPDATE jobs SET lease=0 WHERE job=?", (jid,))
    reopened = Store(store.path)
    reopened.initialize()
    assert ("owner", jid) in reopened.candidates(4)
    current, resumed = reopened.claim("owner", jid, lease_seconds=30)
    assert current["run_id"] != previous["run_id"]
    assert resumed["task"].count("initial-note") == 1
    assert resumed["task"].count("urgent") == 1
    assert "next-only" not in resumed["task"]
    with pytest.raises(RuntimeError):
        store.finish(jid, previous["run_id"], "late", {}, cursor=first["cursor"])
    settled = reopened.finish(
        jid, current["run_id"], "ok", {}, cursor=resumed["cursor"]
    )
    assert settled["status"] == "completed"
    b = reopened.submit("owner", "parent", "next", "follow-up", sid)
    _, next_turn = reopened.claim("owner", b["job_id"])
    assert next_turn["task"].count("next-only") == 1
    assert "urgent" not in next_turn["task"] and "initial-note" not in next_turn["task"]
    assert len(next_turn["history"]) == 1
    assert "next-only" not in next_turn["history"][0][0]


@pytest.mark.parametrize("method", ["submit", "claim"])
async def test_cancel_at_foreground_commit_boundary(
    tmp_path: Path, monkeypatch, method
):
    """Pause after SQL commit, before asyncio.to_thread returns its result."""
    supervisor = Supervisor(tmp_path / "sub.sqlite", Mock())
    await supervisor.start()
    store = supervisor.store
    sid = store.open("owner", "origin", "open")["session_id"]
    original = getattr(store, method)
    committed = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    loop = asyncio.get_running_loop()

    def pause(*args, **kwargs):
        result = original(*args, **kwargs)
        loop.call_soon_threadsafe(committed.set)
        try:
            if not release.wait(timeout=10):
                raise TimeoutError("Database commit was not released")
        finally:
            finished.set()
        return result

    async def forbid_inference(*args, **kwargs):
        pytest.fail("Cancelled delegation reached inference")

    monkeypatch.setattr(supervisor, "_infer", forbid_inference)
    monkeypatch.setattr(store, method, pause)
    task = asyncio.create_task(
        supervisor.delegate(
            "owner", "parent", "request", session_id=sid, request_id="r1"
        )
    )
    try:
        await asyncio.wait_for(committed.wait(), timeout=5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert await asyncio.to_thread(finished.wait, 5)
        monkeypatch.setattr(store, method, original)
        previous = store.submit("owner", "parent", "r1", "request", sid)
        assert previous["status"] == "cancelled"
        receipts = store.inbox("owner", 0, 10)
        assert [(r["job_id"], r["status"]) for r in receipts] == [
            (previous["job_id"], "cancelled")
        ]
        # A different caller should not have to wait for the 120-second deadline.
        b = store.submit("owner", "next", "r2", "unrelated", sid)
        run, work = store.claim("owner", b["job_id"])
        assert work is not None and work["task"] == "unrelated"
        result = store.finish(
            b["job_id"], run["run_id"], "ok", {}, cursor=work["cursor"]
        )
        assert result["status"] == "completed"
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await supervisor.close()


def test_revoking_bound_input_rechecks_all_message_ids(store: Store):
    sid = store.open("owner", "origin", "open")["session_id"]
    store.send("owner", "old", sid, "withdraw-me", "queue", "m1")
    store.send("owner", "active", sid, "still-valid", "queue", "m2")
    job = store.submit("owner", "active", "start", "initial", sid)
    row, work = store.claim("owner", job["job_id"])
    assert "withdraw-me" in work["task"] and "still-valid" in work["task"]
    assert not store.stop_parent("old")
    retry = store.finish(
        job["job_id"], row["run_id"], "stale", {}, cursor=work["cursor"]
    )
    assert retry["status"] == "steered"
    assert "withdraw-me" not in retry["task"] and "still-valid" in retry["task"]
    assert not store.inbox("owner", 0, 10)
    committed = store.finish(
        job["job_id"], row["run_id"], "fresh", {}, cursor=retry["cursor"], rounds=2
    )
    assert committed["status"] == "completed"
    assert [r["output"] for r in store.inbox("owner", 0, 10)] == ["fresh"]


async def test_cancelling_duplicate_observer_preserves_queued_job(
    tmp_path, monkeypatch
):
    supervisor = Supervisor(tmp_path / "observer.sqlite", Mock())
    await supervisor.start()
    store = supervisor.store
    sid = store.open("owner", "origin", "open")["session_id"]
    job = store.submit("owner", "parent", "r1", "request", sid)
    observing = asyncio.Event()

    async def wait(*args, **kwargs):
        observing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(supervisor, "wait", wait)
    observer = asyncio.create_task(
        supervisor.delegate(
            "owner", "parent", "request", session_id=sid, request_id="r1"
        )
    )
    try:
        await asyncio.wait_for(observing.wait(), timeout=5)
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(observer, timeout=5)
        assert store.fetch("owner", job["job_id"])["status"] == "queued"
        row, work = store.claim("owner", job["job_id"])
        finished = store.finish(
            job["job_id"], row["run_id"], "ok", {}, cursor=work["cursor"]
        )
        assert finished["status"] == "completed"
        assert len(store.inbox("owner", 0, 10)) == 1
    finally:
        observer.cancel()
        await asyncio.gather(observer, return_exceptions=True)
        await supervisor.close()
