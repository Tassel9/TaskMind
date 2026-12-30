"""按业务时钟推进窗口，事件控制慢来源。所有检查在临时库上运行。"""

import asyncio

import pytest

from app.connectors.gmail import GmailError
from tests.offline.mandate.test_mandate import clock as clock
from tests.offline.mandate.test_mandate import grant
from tests.offline.mandate.test_mandate import service as service


async def wait_pending(svc, ids):
    """墙钟只用作死锁保护。虚拟时间在所有独立工作完成后才前进。"""
    async with asyncio.timeout(4):
        while True:
            rows = await svc.list()
            if ids <= {r["id"] for r in rows if r["state"] == "pending"}:
                return rows
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("mail_count", [1, 4])
async def test_slow_source_leaves_room_for_independent_file(
    service, clock, mail_count, monkeypatch
):
    monkeypatch.setattr("app.connectors.workspace._SAMPLE_SECONDS", 0)
    email = await grant(service, clock, "gmail")
    file = await grant(service, clock)
    files = set()
    for i in range(5):
        gid = email if i < mail_count else file
        # 同源排队场景使用相同截止，单独考查工作位是否被连接锁占满。
        cutoff = 85 if mail_count == 1 and i == 4 else 1800
        item = await service.create(gid, **clock.window(60 + i, cutoff))
        if gid == file:
            files.add(item["id"])
    clock.advance(65)
    mail = service.connectors.gmail
    scan = asyncio.create_task(service.scan())
    try:
        await asyncio.wait_for(mail.reading.wait(), timeout=3)
        rows = await wait_pending(service, files)
        assert sum(r["state"] == "checking" for r in rows) == 1
        assert not mail.finish.is_set()
        clock.advance(25)
    finally:
        mail.finish.set()
        await scan
    rows = await service.opportunities()
    assert mail.calls == mail_count
    assert all(r["stop_reason"] == "satisfied" for r in rows[:mail_count])
    assert all(r["delivery"] == "pending" for r in rows[mail_count:])
    assert all(r["checked_at"] < r["until"] for r in rows)


async def test_earliest_deadline_observed_first_on_same_connection(
    service, clock, monkeypatch
):
    gid = await grant(service, clock)
    items = [
        await service.create(gid, **clock.window(start, cutoff))
        for start, cutoff in ((60, 600), (61, 180), (62, 180), (63, 100))
    ]
    clock.advance(65)
    claimed = []
    original = service.store.claim

    async def record(mid, version):
        claimed.append(mid)
        return await original(mid, version)

    monkeypatch.setattr(service.store, "claim", record)
    monkeypatch.setattr("app.connectors.workspace._SAMPLE_SECONDS", 0)
    await service.scan()
    assert claimed == [items[i]["id"] for i in (3, 1, 2, 0)]


@pytest.mark.parametrize("phase", [2, 4])
async def test_five_pending_delivered_once_within_each_window(
    service, clock, monkeypatch, phase
):
    monkeypatch.setattr("app.connectors.workspace._SAMPLE_SECONDS", 0)
    gid = await grant(service, clock)
    for seq in range(1, 6):
        item = await service.create(
            gid, **clock.window(60 * seq, 360 if seq == 5 else 1800)
        )
    clock.advance(340)
    await service.scan()
    assert all(r["state"] == "pending" for r in await service.opportunities())
    clock.advance(phase)
    sent = []
    for _ in range(5):
        [notice] = await service.pull()
        sent.append(notice["mandate_id"])
        await service.ack(notice["notification_id"])
        clock.advance(4)
    rows = await service.opportunities()
    assert set(sent) == {r["id"] for r in rows}
    assert sent[0] == item["id"]
    assert all(r["delivery"] == "acknowledged" for r in rows)
    assert all(r["dispatched_at"] < r["until"] for r in rows)
    assert await service.pull() == []


async def test_take_skips_expired_notice_without_wasting_poll(service, clock):
    gid = await grant(service, clock)
    await service.create(gid, **clock.window(10, 15))
    live = await service.create(gid, **clock.window(11, 30))
    clock.advance(12)
    await service.scan()
    clock.advance(3)
    [notice] = await service.pull()
    assert notice["mandate_id"] == live["id"]
    expired, dispatched = await service.opportunities()
    assert expired["stop_reason"] == "missed"
    assert expired["delivery"] == "cancelled"
    assert dispatched["stop_reason"] == "dispatched"


async def test_new_due_item_runs_while_slow_check_still_waits(
    service, clock, monkeypatch
):
    monkeypatch.setattr("app.mandate.service._POLL_SECONDS", 0.05)
    email = await grant(service, clock, "gmail")
    file = await grant(service, clock)
    await service.create(email, **clock.window(10))
    upcoming = await service.create(file, **clock.window(20, 40))
    clock.advance(10)
    mail = service.connectors.gmail
    await service.start()
    try:
        await asyncio.wait_for(mail.reading.wait(), timeout=3)
        clock.advance(10)
        rows = await wait_pending(service, {upcoming["id"]})
        assert rows[0]["state"] == "checking"
        assert mail.calls == 1
    finally:
        mail.finish.set()


async def test_parallel_scans_share_four_positions(service, clock, monkeypatch):
    api = service.connectors
    mail = api.gmail
    for seq in range(7):
        mail.login = f"test-{seq}@example.test"
        gid = await grant(service, clock, "gmail")
        await service.create(gid, **clock.window(10 + seq))
    active = peak = 0
    original = api.observe
    full = asyncio.Event()

    async def count(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 4:
            full.set()
        try:
            return await original(*args, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(api, "observe", count)
    clock.advance(20)
    scans = asyncio.gather(service.scan(), service.scan())
    try:
        await asyncio.wait_for(full.wait(), timeout=3)
        rows = await service.list()
        assert sum(r["state"] == "checking" for r in rows) == 4
    finally:
        mail.finish.set()
        await scans
    assert peak == 4
    assert active == 0
    assert mail.calls == 7
    assert all(r["stop_reason"] == "satisfied" for r in await service.list())


async def test_long_window_survives_stream_of_shorter_windows(
    service, clock, monkeypatch
):
    """每个领取时点增加一个短窗。早到的长窗在余量变小时优先。"""
    monkeypatch.setattr("app.connectors.workspace._SAMPLE_SECONDS", 0)
    gid = await grant(service, clock)
    long = await service.create(gid, **clock.window(10, 36))
    for seq in range(6):
        due = 11 + seq * 4
        await service.create(gid, **clock.window(due, due + 10))
    clock.advance(11)
    received = []
    for _ in range(7):
        await service.scan()
        [note] = await service.pull()
        received.append(note["mandate_id"])
        await service.ack(note["notification_id"])
        clock.advance(4)
    assert received.index(long["id"]) == 4
    rows = await service.opportunities()
    assert len(set(received)) == len(rows) == 7
    assert all(r["dispatched_at"] < r["until"] for r in rows)


@pytest.mark.parametrize("where", ["claim", "observe"])
async def test_independent_check_survives_unexpected_error(
    service, clock, monkeypatch, where, caplog
):
    email = await grant(service, clock, "gmail")
    file = await grant(service, clock)
    failed = await service.create(email, **clock.window(1))
    await service.create(file, **clock.window(2))
    clock.advance(3)
    target = service.store if where == "claim" else service.connectors
    key = failed["id"] if where == "claim" else email
    original = getattr(target, where)
    running = asyncio.Event()

    async def inject(resource, *args, **kwargs):
        if resource == key:
            await running.wait()
            raise RuntimeError("PRIVATE SOURCE")
        running.set()
        return await original(resource, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(target, where, inject)
        await service.scan()
    assert "RuntimeError" in caplog.text and "PRIVATE SOURCE" not in caplog.text
    broken, independent = await service.opportunities()
    assert independent["state"] == "pending"
    assert broken["delivery"] == "none"
    # 租期过去仍有有效窗口，原失败项下次可接续。
    clock.advance(61)
    service.connectors.gmail.finish.set()
    await service.scan()
    recovered, retained = await service.opportunities()
    assert recovered["stop_reason"] == "satisfied"
    assert retained["notification_id"] == independent["notification_id"]


async def test_expired_reads_release_slots_after_clock_jump(
    service, clock, monkeypatch
):
    monkeypatch.setattr("app.mandate.service._POLL_SECONDS", 0.05)
    mail = service.connectors.gmail
    for seq in range(4):
        mail.login = f"slow-{seq}@example.test"
        gid = await grant(service, clock, "gmail")
        await service.create(gid, **clock.window(10, 120))
    last = await service.create(await grant(service, clock), **clock.window(11, 180))
    clock.advance(12)
    scan = asyncio.create_task(service.scan())
    try:
        async with asyncio.timeout(3):
            while mail.calls < 4:
                await asyncio.sleep(0.02)
        clock.advance(108)
        rows = await wait_pending(service, {last["id"]})
        assert all(r["stop_reason"] == "missed" for r in rows[:4])
    finally:
        mail.finish.set()
        await scan
    assert all(r["status"] is None for r in (await service.list())[:4])


@pytest.mark.parametrize("action", ["recheck", "revoke", "stop"])
async def test_stale_check_yields_to_fresh_notice_without_losing_identity(
    service, clock, action
):
    email = await grant(service, clock, "gmail")
    file = await grant(service, clock)
    mail = service.connectors.gmail
    mail.fail = GmailError("模拟邮件接口离线")
    old = await service.create(email, **clock.window(1, 30))
    new = await service.create(file, **clock.window(21, 31))
    clock.advance(1)
    await service.scan()
    clock.advance(20)
    await service.scan()
    pending, _ = await service.opportunities()
    mail.fail = None
    [fresh] = await asyncio.wait_for(service.pull(), 3)
    assert fresh["mandate_id"] == new["id"]
    await service.ack(fresh["notification_id"])
    deferred, _ = await service.opportunities()
    assert deferred["state"] == "scheduled"
    assert deferred["notification_id"] == pending["notification_id"]
    assert mail.calls == 1
    if action == "recheck":
        mail.fail = GmailError("仍然离线")
    elif action == "revoke":
        await service.connectors.revoke(email)
    else:
        await service.update(old["id"], 1, "stop")
    clock.advance(5)
    await service.scan()
    if action == "recheck":
        [notice] = await service.pull()
        assert notice["notification_id"] == pending["notification_id"]
        assert mail.calls == 2
    else:
        assert (await service.opportunities())[0]["delivery"] == "cancelled"
        assert mail.calls == 1
    assert not await service.pull()


async def test_stale_notice_rechecks_now_when_next_scan_would_be_late(service, clock):
    email = await grant(service, clock, "gmail")
    file = await grant(service, clock)
    mail = service.connectors.gmail
    mail.fail = GmailError("离线")
    due = await service.create(email, **clock.window(1, 26))
    later = await service.create(file, **clock.window(21, 40))
    clock.advance(1)
    await service.scan()
    clock.advance(20)
    await service.scan()
    [first] = await service.pull()
    assert first["mandate_id"] == due["id"]
    assert mail.calls == 2
    clock.advance(4)
    [next_item] = await service.pull()
    assert next_item["mandate_id"] == later["id"]
