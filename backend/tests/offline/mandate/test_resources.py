"""真实临时 SQLite、测试工作区和可控时钟，覆盖认领、重查与领取的提交点。"""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.connectors.store import ConnectorError
from app.mandate import MandateService
from app.mandate.goals import Window
from app.mandate.resources import DAILY, RESERVED, Budget, bind_budget, read_budget
from tests.offline.mandate.test_mandate import clock as clock
from tests.offline.mandate.test_mandate import grant
from tests.offline.mandate.test_mandate import service as service


def used(checks=0, rechecks=0, notifications=0):
    return dict(
        checks=checks, rechecks=rechecks, notifications=notifications, model_calls=0
    )


@pytest.mark.parametrize("end", ["stop", "revoke", "missed", "expired"])
async def test_shared_deferral_disappears_on_close_without_another_scan(
    service, clock, monkeypatch, end
):
    monkeypatch.setitem(DAILY, "checks", 0)
    gid = await grant(service, clock)
    item = await service.create(gid, **clock.window(10, 60))
    clock.advance(10)
    await service.scan()
    (waiting,) = await service.list()
    assert waiting["budget"]["blocked"] == "shared_checks"
    if end == "stop":
        await service.update(item["id"], 1, "stop")
    elif end == "revoke":
        await service.connectors.revoke(gid)
    else:
        clock.advance(50 if end == "missed" else 3590)
    (row,) = (await service.goals.snapshot())["mandates"]
    assert row["state"] == "finished" and row["budget"]["blocked"] is None
    assert row["stop_reason"] == {"stop": "stopped", "revoke": "revoked"}.get(end, end)
    assert (await service.list())[0] == row
    assert not await service.pull()


async def test_active_shared_block_wins_over_prior_silent_window(
    service, clock, monkeypatch
):
    clock.now = datetime(2027, 1, 1, tzinfo=UTC)
    monkeypatch.setitem(DAILY, "checks", 1)
    monkeypatch.setitem(RESERVED, "checks", 0)
    gid = await grant(service, clock)
    windows = [
        Window(due_at=w["due_at"], until=w["until"])
        for w in [clock.window(10, 60), clock.window(60, 120)]
    ]
    await service.goals.create(gid, "静默跟进", "UTC", windows, Budget(notifications=0))
    clock.advance(10)
    await service.scan()
    (goal,) = (await service.goals.snapshot())["goals"]
    assert goal["checks"][0]["stop_reason"] == "budget_exhausted"
    assert goal["budget"]["blocked"] == "notifications"
    clock.advance(50)
    await service.scan()
    (goal,) = (await service.goals.snapshot())["goals"]
    assert goal["state"] == "active"
    assert goal["budget"]["blocked"] == "shared_checks"
    assert goal["checks"][1]["budget"]["blocked"] == "shared_checks"
    clock.advance(60)
    (goal,) = (await service.goals.snapshot())["goals"]
    assert goal["state"] == "finished" and goal["stop_reason"] == "missed"
    assert goal["checks"][1]["budget"]["blocked"] is None
    assert goal["budget"]["used"] == used(1)
    assert not await service.pull()


@pytest.mark.parametrize(
    "invalid",
    [
        {"priority": True},
        {"priority": 3},
        {"checks": 0},
        {"checks": "1"},
        {"rechecks": -1},
        {"notifications": 1001},
        {"model_calls": 1},
    ],
)
def test_strict_policy(invalid):
    with pytest.raises(ValidationError):
        Budget(**invalid)


async def test_priorities_and_deadline_apply_to_checks_and_notifications(
    service, clock, monkeypatch
):
    gid = await grant(service, clock)
    items = [
        await service.create(
            gid, **clock.window(i + 1, cutoff), budget=Budget(priority=priority)
        )
        for i, (priority, cutoff) in enumerate(
            [(0, 83), (2, 240), (0, 70), (2, 65), (0, 61)]
        )
    ]
    clock.advance(10)
    order = []
    original = service.store.claim

    async def record(mid, version):
        order.append(mid)
        return await original(mid, version)

    monkeypatch.setattr(service.store, "claim", record)
    await service.scan()
    # 剩余 60 秒在内的按最早截止，其他先比较优先级。
    assert order == [items[i]["id"] for i in (4, 3, 2, 1, 0)]
    assert [(await service.pull())[0]["mandate_id"] for _ in items] == order
    assert (await service.store.resources())["used"] == used(5, 0, 5)


async def test_deadline_reserve_and_restart_even_if_low_claims_first(
    service, clock, monkeypatch
):
    for kind in ("checks", "notifications"):
        monkeypatch.setitem(DAILY, kind, 2)
        monkeypatch.setitem(RESERVED, kind, 1)
    gid = await grant(service, clock)
    low = await service.create(gid, **clock.window(1, 120), budget=Budget(priority=0))
    mail = await grant(service, clock, "gmail")
    service.connectors.gmail.finish.set()
    high = await service.create(mail, **clock.window(2, 180), budget=Budget(priority=2))
    clock.advance(10)
    assert await service.store.claim(low["id"], 1) is None
    await service.scan()
    deferred, first = await service.list()
    assert first["id"] == high["id"] and first["stop_reason"] == "satisfied"
    assert deferred["budget"]["blocked"] == "shared_checks"
    assert deferred["started_at"] is None
    assert deferred["budget"]["used"] == used()
    restarted = MandateService(service.connectors, clock=clock)
    await restarted.initialize()
    await restarted.store.recover()
    await restarted.scan()
    assert (await restarted.store.resources())["used"] == used(1)
    clock.advance(50)
    await restarted.scan()
    assert (await restarted.pull())[0]["mandate_id"] == low["id"]
    assert (await restarted.store.resources())["used"] == used(2, 0, 1)
    assert (await restarted.list())[0]["budget"]["blocked"] is None


async def test_shared_limits_survive_races_and_reset_at_utc_midnight(
    service, clock, monkeypatch
):
    clock.now = datetime(2027, 1, 1, 23, 59, 45, tzinfo=UTC)
    monkeypatch.setitem(DAILY, "notifications", 1)
    monkeypatch.setitem(RESERVED, "notifications", 0)
    gid = await grant(service, clock)
    for index in (1, 2):
        await service.create(gid, **clock.window(index))
    clock.advance(5)
    two = MandateService(service.connectors, clock=clock)
    await two.initialize()
    await asyncio.gather(service.scan(), two.scan())
    a, b = await asyncio.gather(service.pull(), two.pull())
    [first] = a + b
    await asyncio.gather(*(svc.ack(first["notification_id"]) for svc in [service, two]))
    assert (await two.store.resources())["used"] == used(2, 0, 1)
    delivered, waiting = await service.list()
    assert delivered["delivery"] == "acknowledged"
    assert waiting["budget"]["blocked"] == "shared_notifications"
    clock.advance(10)
    assert (await two.store.resources())["used"] == used()
    assert (await two.pull())[0]["mandate_id"] == waiting["id"]
    assert (await service.store.resources())["used"] == used(0, 0, 1)
    assert (await service.list())[1]["budget"]["used"] == used(1, 0, 1)


async def test_claim_restarts_do_not_double_charge_and_revoke_fences_old_reader(
    service, clock, monkeypatch
):
    gid = await grant(service, clock)
    row = await service.create(gid, **clock.window(), budget=Budget(rechecks=0))
    clock.advance(60)
    old = await service.store.claim(row["id"], 1)
    await service.store.recover()
    new = await service.store.claim(row["id"], 1)
    assert new["lease"] != old["lease"]
    assert (await service.store.resources())["used"] == used(1)
    with pytest.raises(ConnectorError):
        await service.store.begin_read(old)
    await service.connectors.revoke(gid)
    observe = AsyncMock()
    monkeypatch.setattr(service.connectors, "observe", observe)
    await service._observe(new)
    assert not observe.await_count and not await service.pull()
    [finished] = await service.list()
    assert finished["stop_reason"] == "revoked"


async def test_reschedule_preserves_budget_across_versions(service, clock):
    gid = await grant(service, clock)
    row = await service.create(gid, **clock.window(), budget=Budget(checks=1))
    clock.advance(60)
    await service.scan()
    revised = await service.update(row["id"], 1, "reschedule", **clock.window())
    assert revised["budget"]["used"] == used(1)
    clock.advance(60)
    await service.scan()
    assert not await service.pull()
    old, new = await service.opportunities()
    assert old["stop_reason"] == "rescheduled" and old["budget"]["blocked"] is None
    assert new["stop_reason"] == "budget_exhausted"
    assert new["budget"]["blocked"] == "checks"
    assert new["started_at"] is None and new["budget"]["used"] == used(1)


@pytest.mark.parametrize("cause", ["ttl", "event", "retry"])
async def test_recheck_limit_guards_scheduler_and_pull(
    service, clock, monkeypatch, cause
):
    gid = await grant(service, clock)
    await service.create(gid, **clock.window(), budget=Budget(rechecks=1))
    clock.advance(60)
    observe = AsyncMock(wraps=service.connectors.observe)
    monkeypatch.setattr(service.connectors, "observe", observe)
    if cause == "retry":
        observe.side_effect = RuntimeError("injected")
    await service.scan()
    if cause == "retry":
        observe.side_effect = None
        clock.advance(61)
    else:
        assert await service.invalidate(gid, "e1", 1)
    await service.scan()
    assert (await service.store.resources())["used"] == used(1, 1)
    if cause == "event":
        assert await service.invalidate(gid, "e2", 2)
        await service.scan()
    else:
        clock.advance(15)
    assert not await service.pull()
    [item] = await service.list()
    assert item["delivery"] == "cancelled" and item["stop_reason"] == "budget_exhausted"
    assert item["budget"]["blocked"] == "rechecks"
    assert observe.await_count == 2


async def test_multiple_wakes_share_one_account_in_one_transaction(service, clock):
    gid = await grant(service, clock)
    owner = uuid4().hex
    async with service.connectors.store.transaction() as db:
        for delay in (1, 2, 3):
            mid = uuid4().hex
            await service.store._insert(
                db, mid, 1, gid, timing=None, **clock.window(delay)
            )
            await bind_budget(
                db, mid, goal_id=owner, budget=Budget(checks=2, notifications=0)
            )
    # 初始化重复执行不得把成员拆成独立账户。
    await service.initialize()
    clock.advance(2)
    await service.scan()
    assert not await service.pull()
    assert all(
        r["budget"]["blocked"] == "notifications" for r in await service.opportunities()
    )
    clock.advance(1)
    await service.scan()
    async with service.connectors.store.transaction() as db:
        total = await read_budget(db, owner, clock())
    assert total["used"] == used(2) and total["blocked"] == "checks"
    assert (await service.store.resources())["used"] == used(2)
