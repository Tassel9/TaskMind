"""真实桌面协议、宿主、临时工作区和模拟模型。检查一次复核的完整权限链。"""

import asyncio
import multiprocessing
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.connectors.service import ConnectorService
from app.connectors.store import ConnectorError
from app.mandate import MandateService
from tests.offline.mandate.test_mandate import Clock
from tests.offline.server.test_agent_server import (
    _require_result,
    _rpc_call,
    make_app,  # noqa: F401
)
from tests.offline.server.test_mandate_integration import HEADERS
from tests.offline.task.test_dependencies import (
    CSV,
    DRAFT,
    accept,
    new_task,
    ref,
    setup,
    snapshot,
)


async def seed(env):
    (env.root / "orders.csv").write_bytes(b"amount\n7\n-4\n")
    total = await accept(env, await new_task(env, "analysis"), "合计=3", goal=CSV)
    draft = await env.deps.revise(
        ref(await new_task(env, "author")),
        path="quarter.md",
        publish=True,
        exact_content=DRAFT,
    )
    draft = await accept(env, await env.deps.grant(ref(total), ref(draft)), DRAFT)
    env.total = await env.tasks.get(total.id)
    env.draft = draft
    env.other = await new_task(env, "unrelated")
    return env


def replace_csv(env):
    (env.root / "orders.csv").write_bytes(b"amount\n7\n-2\n")


def test_desktop_scoped_review_end_to_end(make_app, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.delenv("TASKMIND_DELIVERY_REVIEWS", raising=False)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    monkeypatch.setattr("app.sandbox.windows.recover_orphaned_sessions", lambda: {})
    app, host, adapter = make_app()
    root = tmp_path / "workspace"
    root.mkdir()
    host.workspace_root = host.connectors.root = root
    app.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
    with TestClient(app, client=("127.0.0.1", 10023)) as client:
        env = client.portal.call(
            seed,
            SimpleNamespace(
                root=root,
                tasks=host.task_store,
                deps=host.task_store.dependencies,
                registry=host.tool_registry,
                checkpoints=host.checkpoint_store,
            ),
        )
        clock = Clock()
        clock.now = datetime(2027, 1, 6, 4, 30, tzinfo=UTC)
        host.mandates.store.clock = clock
        with client.websocket_connect("/rpc") as public:
            for method in ("previewDelivery", "createDelivery", "open"):
                error, _ = _rpc_call(public, 1, "mandate." + method)
                assert "桌面" in error["error"]["message"]
        with client.websocket_connect("/rpc", headers=HEADERS) as ws:

            def rpc(op, fail=False, **kwargs):
                response, events = _rpc_call(ws, 1, "mandate." + op, kwargs)
                assert not events
                if fail:
                    assert "error" in response
                    return
                return _require_result(response)

            target = ref(env.draft).model_dump()
            preview = rpc("previewDelivery", target=target)["preview"]
            assert "风险" not in str(preview) and "fingerprint" not in str(preview)
            assert preview["items"][1]["input_path"] == "orders.csv"
            ids = [i["task_id"] for i in preview["items"]]
            payload = dict(
                confirmed=True,
                allow_mark=True,
                target=target,
                budget=dict(priority=0, checks=1, rechecks=0, notifications=1),
                approved_task_ids=ids,
                scope_id=preview["scope_id"],
                schedule=dict(
                    timezone="Asia/Shanghai",
                    due_at="2027-01-06T14:00:00+08:00",
                    until="2027-01-06T14:35:00+08:00",
                ),
            )
            for change in (
                {"confirmed": 1},
                {"allow_mark": False},
                {"budget": {"priority": True}},
                {"scope_id": "a" * 64},
                {"approved_task_ids": ids[:1]},
                {"approved_task_ids": ids + ids},
                {"approved_task_ids": ids + [env.other.id]},
            ):
                rpc("createDelivery", fail=True, **(payload | change))
            assert not rpc("list")["mandates"]
            first = rpc("createDelivery", **payload)["mandate"]
            rpc("createDelivery", fail=True, **payload)
            rpc(
                "create",
                fail=True,
                grant_id=first["grant_id"],
                confirmed=True,
                schedule=payload["schedule"],
            )
            key = dict(mandate_id=first["id"], version=1)
            review = dict(
                role="owner",
                review_at="2027-01-06T16:20:00+08:00",
                review_minutes=45,
                draft_minutes=20,
                request_cutoff="2027-01-06T13:10:00+08:00",
                request_minutes=8,
                notice_minutes=12,
            )
            schedule = dict(
                timezone="Asia/Shanghai",
                review=review,
                until="2027-01-06T14:00:00+08:00",
            )
            args = dict(confirmed=True, action="reschedule", **key)
            rpc(
                "update",
                fail=True,
                **args,
                schedule=schedule | {"review": review | {"role": "attendee"}},
            )
            revised = rpc("update", **args, schedule=schedule)["mandate"]
            assert revised["provider"] == "delivery" and revised["version"] == 2
            assert revised["timing"]["source_due"] == "2027-01-06T07:15:00+00:00"
            assert revised["due_at"] == "2027-01-06T04:50:00+00:00"
            assert revised["until"] == "2027-01-06T05:02:00+00:00"
            assert rpc("open", **key)["target"] is None
            rpc("update", fail=True, **args, schedule=schedule)
            replace_csv(env)
            clock.advance(1200)
            client.portal.call(host.mandates.scan)
            [row] = rpc("opportunities")["opportunities"]
            assert row["status"] == "unsatisfied" and row["delivery"] == "pending"
            assert row["changed_task_ids"] == [env.total.id]
            assert set(row["affected_task_ids"]) == set(ids)
            assert {t["path"] for t in row["affected"]} == {"sum.md", "quarter.md"}
            assert not {"observation", "scope", "ticket", "lease"}.intersection(row)
            assert row["first_pending_at"] == clock().isoformat()
            [note] = rpc("pull")["notifications"]
            assert not rpc("pull")["notifications"]
            assert all(
                s not in str(note)
                for s in ("orders.csv", "quarter.md", "合计", env.draft.id)
            )
            key["version"] = 2
            rpc("ack", notification_id=note["notification_id"], channel="foreground")
            rpc("ack", notification_id=note["notification_id"], channel="system")
            current = rpc("open", **key)["target"]
            assert current["task_id"] == env.draft.id
            assert current["expected_revision"] == env.draft.revision + 1
            clock.advance(30)
            rpc("update", **key, action="handled", confirmed=True)
            [history] = rpc("list")["mandates"]
            assert history["channel"] == "foreground" and history["observations"] == 1
            assert history["opened_at"] < history["handled_at"]
            assert history["stop_reason"] == "dispatched"
            assert history["delivery"] == "acknowledged"
            assert history["budget"]["priority"] == 0
            assert (
                history["budget"]["used"]
                == rpc("resources")["used"]
                == dict(checks=1, rechecks=0, notifications=1, model_calls=0)
            )
            assert client.portal.call(env.tasks.get, env.other.id) == env.other
            assert not adapter.requests


async def service_for(folder, clock, *, seed_data=False, enabled=True):
    env = await setup(folder)
    if seed_data:
        await seed(env)
    api = ConnectorService(folder / "app.db", env.root)
    await api.initialize()
    env.service_m = MandateService(api, clock=clock)
    await env.service_m.initialize(tasks=env.deps if enabled else None)
    return env


async def schedule(env, clock, delay=60):
    reviews = env.service_m.require_reviews()
    target = ref(env.draft)
    preview = await reviews.preview(target)
    return await reviews.create(
        target,
        preview["scope_id"],
        [i["task_id"] for i in preview["items"]],
        **clock.window(delay),
        timing=None,
    )


@pytest.fixture
async def prepared(tmp_path):
    clock = Clock()
    env = await service_for(tmp_path, clock, seed_data=True)
    row = await schedule(env, clock)
    yield env, env.service_m, row, clock
    env.service_m.connectors.close()


async def test_valid_and_temporary_read_failure(prepared, monkeypatch):
    env, service, first, clock = prepared
    await schedule(env, clock, delay=180)
    with monkeypatch.context() as scoped:

        def blocked(*args, **kwargs):
            raise PermissionError()

        scoped.setattr("app.verification.csv_sum.checked_file", blocked)
        clock.advance(60)
        await service.scan()
        [rec] = await service.opportunities()
        assert rec["status"] == "unknown" and not rec["affected_task_ids"]
        [note] = await service.pull()
        assert note["status"] == "unknown" and note["mandate_id"] == first["id"]
    assert await env.tasks.get(env.draft.id) == env.draft
    assert await env.tasks.get(env.total.id) == env.total
    clock.advance(120)
    await service.scan()
    assert not await service.pull()
    assert (await service.opportunities())[1]["stop_reason"] == "satisfied"


@pytest.mark.parametrize(
    "action", ["stop", "revoke", "handled", "reschedule", "delete", "unshare"]
)
async def test_late_observation_cannot_promote_stale_delivery(
    prepared, monkeypatch, action
):
    env, service, row, clock = prepared
    observed, release = asyncio.Event(), asyncio.Event()
    original = env.deps.observe_review

    async def delayed(*args):
        fact = await original(*args)
        observed.set()
        await release.wait()
        return fact

    monkeypatch.setattr(env.deps, "observe_review", delayed)
    replace_csv(env)
    clock.advance(60)
    worker = asyncio.create_task(service.scan())
    try:
        await asyncio.wait_for(observed.wait(), 10)
        if action == "delete":
            await env.tasks.delete(env.draft.id)
        elif action == "unshare":
            await env.deps.revoke(ref(env.draft), env.draft.dependencies[0].grant_id)
        else:
            values = clock.window() if action == "reschedule" else {}
            await service.update(row["id"], 1, action, **values)
    finally:
        release.set()
        await worker
    assert not await service.pull()
    assert await env.tasks.get(env.total.id) == env.total
    [old] = await service.opportunities()
    assert not old["status"] and not old["notification_id"]
    assert old["stop_reason"] in ("handled", "revoked", "stopped", "rescheduled")
    if action == "reschedule":
        [new] = await service.list()
        assert new["state"] == "scheduled" and new["version"] == 2


@pytest.mark.parametrize(
    "action", ["revoke", "delete", "unshare", "reschedule", "expire"]
)
async def test_pending_withdrawal_or_reschedule(prepared, action):
    env, service, row, clock = prepared
    replace_csv(env)
    clock.advance(60)
    await service.scan()
    [pending] = await service.list()
    assert pending["delivery"] == "pending"
    if action == "delete":
        await env.tasks.delete(env.draft.id)
    elif action == "unshare":
        draft = await env.tasks.get(env.draft.id)
        await env.deps.revoke(ref(draft), draft.dependencies[0].grant_id)
    elif action == "expire":
        clock.advance(1800)
    else:
        values = clock.window() if action == "reschedule" else {}
        await service.update(row["id"], 1, action, **values)
    assert not await service.pull()
    [old] = await service.opportunities()
    assert old["delivery"] == "cancelled"
    assert not await service.open_target(row["id"], 1)
    if action == "reschedule":
        clock.advance(60)
        await service.scan()
        [replacement] = await service.pull()
        assert replacement["notification_id"] != pending["notification_id"]
        assert replacement["version"] == 2
        [history, current] = await service.opportunities()
        assert history["observations"] == 1
        assert current["observations"] == 0
        assert current["observed_at"] == history["observed_at"]
        assert (await env.tasks.get(env.draft.id)).revision == env.draft.revision + 1
    assert await snapshot(env, env.total) == "合计=3".encode()


async def test_concurrent_pull_and_receipt_recovery(prepared, tmp_path):
    env, service, _, clock = prepared
    replace_csv(env)
    clock.advance(60)
    await asyncio.gather(service.scan(), service.scan())
    one, two = await asyncio.gather(service.pull(), service.pull())
    [note] = one + two
    restarted = (await service_for(tmp_path, clock)).service_m
    assert not await restarted.pull()
    [row] = await restarted.list()
    assert row["delivery"] == "unknown" and not row.get("opened_at")
    await restarted.ack(note["notification_id"], "system")
    [row] = await restarted.list()
    assert row["channel"] == "system" and row["delivery"] == "acknowledged"


async def test_disabling_preserves_ordinary_grants_and_never_replays(
    prepared, tmp_path
):
    env, service, _, clock = prepared
    api = service.connectors
    gid = await api.create_grant(
        "window",
        await api.start("workspace"),
        path="absent",
        background=True,
        expires_at=clock() + timedelta(hours=1),
    )
    await service.create(gid, **clock.window(90))
    replace_csv(env)
    clock.advance(60)
    await service.scan()
    disabled = (await service_for(tmp_path, clock, enabled=False)).service_m
    with pytest.raises(ConnectorError):
        disabled.require_reviews()
    clock.advance(30)
    await disabled.scan()
    [note] = await disabled.pull()
    assert note["provider"] == "workspace"
    again = (await service_for(tmp_path, clock)).service_m
    await again.scan()
    assert not await again.pull()
    [review, ordinary] = await again.list()
    assert review["stop_reason"] == "disabled" and review["delivery"] == "cancelled"
    assert ordinary["stop_reason"] == "dispatched"
    assert not await again.open_target(review["id"], 1)


def _interrupt(folder, when, stage):
    """独立进程在持久化边界立即退出，无正常关机清理。"""

    async def run():
        clock = Clock()
        clock.now = when
        env = await service_for(folder, clock)
        if stage == "partial":
            save = env.deps._save

            async def save_then_exit(task, graph):
                await save(task, graph)
                if task.owner_conversation_id == "analysis":
                    os._exit(77)

            env.deps._save = save_then_exit
        await env.service_m.scan()
        [row] = await env.service_m.list()
        assert row["delivery"] == "pending"
        if stage == "dispatched":
            assert len(await env.service_m.pull()) == 1
        os._exit(77)

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["partial", "pending", "dispatched"])
async def test_crash_and_two_restarts(prepared, tmp_path, stage):
    env, _, _, clock = prepared
    replace_csv(env)
    clock.advance(60)
    child = multiprocessing.get_context("spawn").Process(
        target=_interrupt,
        args=(tmp_path, clock(), stage),
    )
    child.start()
    try:
        await asyncio.to_thread(child.join, 45)
        assert child.exitcode == 77
    finally:
        if child.is_alive():
            child.terminate()
            child.join()
    before = (await env.service_m.list())[0]
    assert before["observations"] == 1
    assert (
        before["state"]
        == {"partial": "checking", "pending": "pending", "dispatched": "finished"}[
            stage
        ]
    )
    notices = []
    for _ in range(2):
        restored = await service_for(tmp_path, clock)
        service = restored.service_m
        await service.store.recover()
        await service.scan()
        notices.extend(await service.pull())
        [row] = await service.list()
        assert row["delivery"] == "unknown"
        assert row["stop_reason"] == "dispatched"
        assert row["status"] == "unsatisfied"
        assert row["observations"] == 1
        assert row["budget"]["used"] == dict(
            checks=1, rechecks=0, notifications=1, model_calls=0
        )
        for original in (env.draft, env.total):
            current = await restored.tasks.get(original.id)
            assert current.review_required
            assert current.revision == original.revision + 1
            assert await snapshot(restored, original) == await snapshot(env, original)
        assert await restored.tasks.get(env.other.id) == env.other
        clock.advance(10)
    assert len(notices) == (0 if stage == "dispatched" else 1)
    if stage != "partial":
        assert row["notification_id"] == before["notification_id"]
    await service.ack(row["notification_id"], "system")
    assert (await service.list())[0]["delivery"] == "acknowledged"
