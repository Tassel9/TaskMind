"""真实 Host + 桌面 RPC + 临时文件，模型使用可计数的离线替身。"""

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.mandate.timing import Review
from app.run.ownership import DatabaseInUseError
from tests.offline.server.test_agent_server import (
    _require_result,
    _rpc_call,
    make_app,  # noqa: F401
)

HEADERS = {"origin": "null", "X-TaskMind-Desktop": "d" * 64}


def test_reminder_lifecycle_without_model(make_app, tmp_path):  # noqa: F811
    app, host, adapter = make_app()
    host.connectors.root = tmp_path
    app.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
    with TestClient(app, client=("127.0.0.1", 10023)) as client:
        with client.websocket_connect("/rpc") as ws:
            for method in (
                "list",
                "create",
                "update",
                "pull",
                "ack",
                "opportunities",
                "resources",
            ):
                assert "error" in _rpc_call(ws, 1, "mandate." + method)[0]
            for action in ("grant", "review", "revise", "revoke"):
                response, _ = _rpc_call(ws, 1, "task.dependencies." + action)
                assert "桌面" in response["error"]["message"]

        with client.websocket_connect("/rpc", headers=HEADERS) as ws:

            def call(method, **params):
                response, events = _rpc_call(ws, 1, method, params)
                assert not events
                return _require_result(response)

            now = datetime.now(UTC)
            host.mandates.store.clock = lambda: now

            def at(minutes):
                return (now + timedelta(minutes=minutes)).isoformat()

            cid = call("connections.start", provider="workspace", confirmed=True)

            def create(path, offset):
                grant = call(
                    "grants.create",
                    connection_id=cid["connection_id"],
                    confirmed=True,
                    path=path,
                    background=True,
                    expires_at=at(600),
                )
                schedule = dict(
                    timezone="Asia/Shanghai", due_at=at(offset), until=at(90)
                )
                args = dict(
                    **grant, schedule=schedule, budget=dict(priority=2, checks=3)
                )
                denied = _rpc_call(ws, 1, "mandate.create", dict(**args, confirmed=1))
                assert "error" in denied[0]
                return call("mandate.create", **args, confirmed=True)["mandate"]

            missing = create("absent.csv", 5)
            present = create("ready.csv", 6)
            other = create("other.csv", 7)
            args = dict(
                mandate_id=other["id"],
                version=1,
                action="reschedule",
                confirmed=True,
                schedule=dict(
                    timezone="UTC",
                    until=at(120),
                    review=dict(
                        role="owner",
                        review_at=at(240),
                        review_minutes=60,
                        draft_minutes=30,
                        request_cutoff=at(120),
                        request_minutes=10,
                        notice_minutes=15,
                    ),
                ),
            )
            revised = call("mandate.update", **args)["mandate"]
            assert revised["due_at"] == at(95) and revised["version"] == 2
            assert revised["timing"]["source_due"] == at(150)
            assert revised["timing"]["decision_at"] == at(110)
            assert revised["until"] == at(110)
            assert "error" in _rpc_call(ws, 1, "mandate.update", args)[0]
            assert not call("mandate.pull")["notifications"]
            assert not call("mandate.opportunities")["opportunities"]
            (tmp_path / "ready.csv").write_bytes(b"ok")
            now += timedelta(minutes=10)
            client.portal.call(host.mandates.scan)
            rows = {v["id"]: v for v in call("mandate.list")["mandates"]}
            assert rows[present["id"]]["stop_reason"] == "satisfied"
            assert rows[other["id"]]["state"] == "scheduled"
            assert len(call("mandate.opportunities")["opportunities"]) == 2
            (note,) = call("mandate.pull")["notifications"]
            assert note["mandate_id"] == missing["id"]
            assert note["status"] == "unsatisfied" and "absent.csv" not in str(note)
            assert not call("mandate.pull")["notifications"]
            for _ in range(2):
                call("mandate.ack", notification_id=note["notification_id"])
            call("grants.revoke", grant_id=other["grant_id"])
            rows = {v["id"]: v for v in call("mandate.list")["mandates"]}
            assert rows[missing["id"]]["delivery"] == "acknowledged"
            assert rows[other["id"]]["stop_reason"] == "revoked"
            assert rows[missing["id"]]["budget"]["priority"] == 2
            assert rows[other["id"]]["budget"]["limits"]["checks"] == 3
            assert call("mandate.resources")["used"] == dict(
                checks=2, rechecks=0, notifications=1, model_calls=0
            )
            assert adapter.requests == []


def test_weekly_role_and_two_deadlines():
    review = Review(
        role="owner",
        review_at="2027-01-06T15:00:00+08:00",
        review_minutes=60,
        draft_minutes=30,
        request_cutoff="2027-01-06T11:00:00+08:00",
        request_minutes=10,
        notice_minutes=15,
    )
    due, timing = review.calculate()
    assert timing["source_due"] == "2027-01-06T05:30:00+00:00"
    assert timing["decision_at"] == "2027-01-06T02:50:00+00:00"
    assert due == datetime(2027, 1, 6, 2, 35, tzinfo=UTC)
    assert review.model_copy(update={"role": "attendee"}).calculate()[0] is None


async def test_exclusive_startup_and_release(make_app):  # noqa: F811
    _, one, _ = make_app()
    _, two, _ = make_app()
    await asyncio.gather(one.start(), one.start())
    try:
        with pytest.raises(DatabaseInUseError):
            await two.start()
        assert two.run_manager is None and two.automation_scheduler is None
    finally:
        await one.close()
    await two.start()
    await two.close()


async def test_failure_before_recovery_releases_lock(make_app, monkeypatch):  # noqa: F811
    _, one, _ = make_app()
    _, two, _ = make_app()

    async def fail():
        raise RuntimeError("injected")

    monkeypatch.setattr(one.connectors, "initialize", fail)
    with pytest.raises(RuntimeError, match="injected"):
        await one.start()
    await two.start()
    await two.close()


async def test_shutdown_waits_for_start_and_survives_disconnect(
    make_app,  # noqa: F811
    monkeypatch,
):
    _, one, _ = make_app(blocking=True)
    _, two, _ = make_app()
    await one.start()
    manager = one.run_manager
    started, release, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    mark = one.run_store.mark_started
    stop = manager.stop_accepting

    async def blocked(key):
        row = await mark(key)
        started.set()
        await release.wait()
        return row

    async def stop_entry():
        closing.set()
        await stop()

    monkeypatch.setattr(one.run_store, "mark_started", blocked)
    monkeypatch.setattr(manager, "stop_accepting", stop_entry)
    begin = asyncio.create_task(manager.start("test"))
    await asyncio.wait_for(started.wait(), 5)
    waiter = asyncio.create_task(one.close())
    try:
        await asyncio.wait_for(closing.wait(), 5)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        with pytest.raises(DatabaseInUseError):
            await two.start()
        with pytest.raises(RuntimeError):
            await manager.start("closed")
    finally:
        release.set()
        await asyncio.wait_for(one.close(), 10)
    rid, task = await begin
    assert task.done() and not manager.active_run_ids
    await two.start()
    try:
        assert (await two.run_store.require(rid)).status.value == "interrupted"
        with pytest.raises(RuntimeError):
            await manager.start("stale")
    finally:
        await two.close()


async def test_retry_after_worker_cannot_stop(make_app, monkeypatch):  # noqa: F811
    _, one, _ = make_app()
    _, two, _ = make_app()
    await one.start()

    async def fail():
        raise RuntimeError("worker still running")

    with monkeypatch.context() as patch:
        patch.setattr(one.mandates, "stop", fail)
        with pytest.raises(RuntimeError, match="worker still running"):
            await one.close()
        with pytest.raises(DatabaseInUseError):
            await two.start()
    await one.close()
    await two.start()
    await two.close()


def test_real_worker_fires_once_and_receipt_survives_host_restart(
    make_app,  # noqa: F811
    tmp_path,
):
    """真实时钟等后台扫描，桌面接收后断开，第二任宿主只补收据。"""
    app, host, model = make_app()
    host.connectors.root = tmp_path
    app.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
    with TestClient(app, client=("127.0.0.1", 10023)) as client:
        with client.websocket_connect("/rpc", headers=HEADERS) as ws:

            def call(method, **params):
                return _require_result(_rpc_call(ws, 1, method, params)[0])

            cid = call("connections.start", provider="workspace", confirmed=True)
            now = datetime.now(UTC)
            gid = call(
                "grants.create",
                **cid,
                confirmed=True,
                path="pending.csv",
                background=True,
                expires_at=(now + timedelta(hours=1)).isoformat(),
            )
            schedule = dict(
                timezone="UTC",
                due_at=(now + timedelta(seconds=2)).isoformat(),
                until=(now + timedelta(minutes=10)).isoformat(),
            )
            call("mandate.create", **gid, schedule=schedule, confirmed=True)
            end = time.monotonic() + 16
            while time.monotonic() < end:
                notes = call("mandate.pull")["notifications"]
                if notes:
                    break
                time.sleep(0.25)
            assert len(notes) == 1
            notification = notes[0]["notification_id"]
            assert not model.requests
    app, host, model = make_app()
    host.connectors.root = tmp_path
    app.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
    with TestClient(app, client=("127.0.0.1", 10023)) as client:
        with client.websocket_connect("/rpc", headers=HEADERS) as ws:
            assert not call("mandate.pull")["notifications"]
            assert call("mandate.list")["mandates"][0]["delivery"] == "unknown"
            call("mandate.ack", notification_id=notification)
            assert call("mandate.list")["mandates"][0]["delivery"] == "acknowledged"
            assert not model.requests


async def test_shutdown_waits_for_reconciliation(
    make_app,  # noqa: F811
    monkeypatch,
):
    _, one, _ = make_app()
    _, other, _ = make_app()
    await one.start()
    manager = one.run_manager
    entered, release = asyncio.Event(), asyncio.Event()
    recover = manager._reconcile_owned

    async def hold():
        entered.set()
        await release.wait()
        return await recover()

    monkeypatch.setattr(manager, "_reconcile_owned", hold)
    reconciling = asyncio.create_task(manager.reconcile())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        stopping = asyncio.create_task(one.close())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not stopping.done()
        with pytest.raises(DatabaseInUseError):
            await other.start()
    finally:
        release.set()
        await reconciling
        await one.close()
    await stopping
    assert await manager.reconcile() == ()
    await other.start()
    await other.close()
