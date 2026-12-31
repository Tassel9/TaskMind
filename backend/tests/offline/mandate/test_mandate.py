"""真实临时工作区、模拟 Gmail 和带时区的可控时钟。"""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from app.connectors import gmail
from app.connectors.service import ConnectorService
from app.connectors.store import ConnectorError
from app.mandate import MandateService
from tests.offline.connectors.test_gmail import Google, message
from tests.offline.connectors.test_service import MailFixture


class Clock:
    def __init__(self):
        self.now = datetime.now(UTC)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)

    def window(self, delay=60, cutoff=1800):
        return {
            "due_at": self.now + timedelta(seconds=delay),
            "until": self.now + timedelta(seconds=cutoff),
            "timezone": "Asia/Shanghai",
        }


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("app.connectors.store.now", clock)
    monkeypatch.setattr("app.connectors.service.now", clock)
    return clock


@pytest.fixture
async def service(tmp_path, clock):
    connectors = ConnectorService(
        tmp_path / "db", tmp_path, gmail=MailFixture(), qqmail=MailFixture()
    )
    await connectors.initialize()
    service = MandateService(connectors, clock=clock)
    await service.initialize()
    yield service
    await service.stop()
    connectors.close()


async def grant(service, clock, provider="workspace", *, background=True):
    api = service.connectors
    cid = await api.start(provider)
    if provider == "workspace":
        target = {"path": "PRIVATE-name.txt"}
    else:
        pick = (await api.recent("window", cid))[0]
        target = {"selection_id": pick["selection_id"]}
    return await api.create_grant(
        "window",
        cid,
        expires_at=clock() + timedelta(hours=1),
        background=background,
        **target,
    )


async def test_background_grant_is_required_and_does_not_schedule(service, clock):
    gid = await grant(service, clock, background=False)
    with pytest.raises(ConnectorError, match="后台"):
        await service.create(gid, **clock.window())
    gid = await grant(service, clock, "gmail")
    await service.scan()
    assert await service.list() == []
    assert service.connectors.gmail.calls == 0
    for window in (
        clock.window(0),
        clock.window(61, 60),
        clock.window(30, 3601),
        dict(clock.window(), timezone="bad-zone"),
        dict(clock.window(), due_at=clock().replace(tzinfo=None)),
    ):
        with pytest.raises(ConnectorError):
            await service.create(gid, **window)
    item = await service.create(gid, **clock.window(10, 3600))
    with pytest.raises(ConnectorError, match="已有"):
        await service.create(gid, **clock.window(10, 1200))
    assert await service.list() == [item]


async def test_single_claim_delivery_and_lost_receipt(service, clock, monkeypatch):
    gid = await grant(service, clock)
    api = service.connectors
    other = MandateService(api, clock=clock)
    await other.initialize()
    observe = AsyncMock(wraps=api.observe)
    monkeypatch.setattr(api, "observe", observe)
    item = await service.create(gid, **clock.window())
    await service.scan()
    assert not observe.await_count and not await service.opportunities()
    clock.advance(60)
    assert (await service.opportunities())[0]["started_at"] is None
    await asyncio.gather(service.scan(), other.scan(), service.scan())
    assert observe.await_count == 1
    assert observe.await_args.kwargs["background"] is True
    row = (await service.list())[0]
    assert (row["status"], row["delivery"]) == ("unsatisfied", "pending")
    await service.ack(row["notification_id"])  # 不接受尚未领取的伪回执
    first, second = await asyncio.gather(service.pull(), other.pull())
    [notice] = first + second
    assert notice["mandate_id"] == item["id"]
    assert "PRIVATE" not in repr(notice)
    assert notice["notification_id"] == row["notification_id"]
    restarted = MandateService(api, clock=clock)
    await restarted.initialize()
    await restarted.scan()
    assert await restarted.pull() == []
    assert (await restarted.list())[0]["delivery"] == "unknown"
    await restarted.ack(notice["notification_id"])
    acked = (await restarted.list())[0]
    assert (acked["stop_reason"], acked["delivery"]) == ("dispatched", "acknowledged")
    clock.advance(5)
    await restarted.ack(notice["notification_id"])
    assert await restarted.list() == [acked]
    assert observe.await_count == 1


@pytest.mark.parametrize("action", ["stop", "handled", "reschedule", "revoke"])
async def test_pending_cancel_and_version_history(service, clock, action):
    gid = await grant(service, clock)
    timing = {"source": "review", "revision": 2}
    item = await service.create(gid, **clock.window(), timing=timing)
    mid = item["id"]
    clock.advance(60)
    await service.scan()
    assert (await service.list())[0]["delivery"] == "pending"
    if action == "revoke":
        await service.connectors.revoke(gid)
    elif action == "reschedule":
        with pytest.raises(ConnectorError):
            await service.update(mid, 1, "reschedule", **clock.window(0))
        assert (await service.list())[0]["delivery"] == "pending"
        next_item = await service.update(mid, 1, action, **clock.window())
        assert next_item["version"] == 2 and next_item["timing"] is None
        assert next_item["status"] is None and next_item["delivery"] == "none"
    else:
        await service.update(mid, 1, action)
    with pytest.raises(ConnectorError):
        await service.update(mid, 1, "handled")
    assert not await service.pull()
    [old] = await service.opportunities()
    expected = {
        "revoke": "revoked",
        "reschedule": "rescheduled",
        "stop": "stopped",
        "handled": "handled",
    }
    assert old["timing"] == timing and old["stop_reason"] == expected[action]
    assert old["state"] == "finished" and old["delivery"] == "cancelled"
    if action == "reschedule":
        clock.advance(60)
        await service.scan()
        assert (await service.pull())[0]["version"] == 2
        assert len(await service.opportunities()) == 2


@pytest.mark.parametrize("action", ["stop", "reschedule", "revoke", "handled"])
async def test_inflight_observation_is_discarded(service, clock, action):
    gid = await grant(service, clock, "gmail")
    item = await service.create(gid, **clock.window())
    mail = service.connectors.gmail
    clock.advance(60)
    running = asyncio.create_task(service.scan())
    await asyncio.wait_for(mail.reading.wait(), 2)
    if action == "revoke":
        await service.connectors.revoke(gid)
    else:
        params = clock.window() if action == "reschedule" else {}
        await service.update(item["id"], 1, action, **params)
    mail.finish.set()
    await running
    assert not await service.pull()
    assert (await service.list())[0]["status"] is None
    if action != "revoke":
        assert (await service.connectors.store.require_grant(gid, True))[
            "latest"
        ] is None


async def test_expired_unstarted_and_cancelled_before_due(service, clock):
    gid = await grant(service, clock, "gmail")
    item = await service.create(gid, **clock.window(15, 120))
    await service.update(item["id"], 1, "stop")
    await service.create(gid, **clock.window(60, 120))
    clock.advance(120)
    [miss] = await service.opportunities()
    assert miss["started_at"] is None
    await service.scan()
    [miss] = await service.opportunities()
    assert miss["stop_reason"] == "missed" and miss["started_at"] is None
    assert not service.connectors.gmail.calls and not await service.pull()


@pytest.mark.parametrize("change", ["ttl", "manual", "event"])
async def test_recheck_before_delivery(service, clock, tmp_path, change):
    gid = await grant(service, clock)
    await service.create(gid, **clock.window())
    clock.advance(60)
    await service.scan()
    assert (await service.list())[0]["state"] == "pending"
    (tmp_path / "PRIVATE-name.txt").write_bytes(b"EXAMPLE")
    if change == "ttl":
        clock.advance(15)
    elif change == "manual":
        clock.advance(1)
        await service.connectors.observe(gid, background=False)
    else:
        assert await service.invalidate(gid, "event2", 2)
        assert not await service.invalidate(gid, "event2", 3)
        assert not await service.invalidate(gid, "event1", 1)
        assert not await service.pull()
        await service.scan()
    assert not await service.pull()
    [row] = await service.list()
    assert row["stop_reason"] == "satisfied" and row["delivery"] == "cancelled"


async def test_recover_after_claim_checks_latest_and_fences_old_observer(
    service, clock, tmp_path
):
    gid = await grant(service, clock)
    item = await service.create(gid, **clock.window())
    clock.advance(60)
    old = await service.store.claim(item["id"], 1)
    assert old
    (tmp_path / "PRIVATE-name.txt").write_bytes(b"EXAMPLE")
    await service.start()
    async with asyncio.timeout(3):
        while (await service.list())[0]["state"] != "finished":
            await asyncio.sleep(0.02)
    await service.store.decide(
        old,
        {
            "status": "unsatisfied",
            "reason": "stale",
            "observed_at": clock().isoformat(),
        },
    )
    [row] = await service.list()
    assert row["stop_reason"] == "satisfied" and row["source_at"]
    assert row["delivery"] == "none" and not await service.pull()


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (message("m2", outgoing=True), "satisfied"),
        (message("m2", outgoing=True, labels=["DRAFT"]), "unsatisfied"),
        (message("m2", outgoing=True, To="other@example.test"), "unsatisfied"),
        (message("m2", outgoing=True, **{"In-Reply-To": "<x@y.test>"}), "unsatisfied"),
        (message("m2", outgoing=True, From="alias@example.test"), "unknown"),
        (None, "unknown"),
    ],
)
async def test_gmail_wake_late_metadata_only(
    service, clock, monkeypatch, reply, expected
):
    # 模拟原信 00:00，约定 00:00:30，实际发出 00:01，休眠 20 分钟。
    clock.now = datetime(2026, 1, 1, tzinfo=UTC)
    google = Google()
    monkeypatch.setattr(
        gmail, "consent", AsyncMock(return_value={"code": "no-network"})
    )
    service.connectors.gmail = google.provider()
    gid = await grant(service, clock, "gmail")
    await service.create(gid, **clock.window(30))
    google.responses.append(
        httpx.Response(200, json={"id": "t1", "messages": [message(), reply]})
        if reply
        else httpx.Response(404)
    )
    clock.advance(30 + 20 * 60)
    await service.scan()
    [row] = await service.list()
    assert row["late"] and row["status"] == expected
    notices = await service.pull()
    if expected == "satisfied":
        assert row["stop_reason"] == "satisfied"
        assert row["due_at"] < row["source_at"] < row["observed_at"]
        assert not notices
    else:
        assert len(notices) == 1 and notices[0]["status"] == expected
        assert ("暂时无法" in notices[0]["body"]) == (expected == "unknown")
    assert "@" not in repr(notices) + repr(row)
    assert "NEVER_RETURNED" not in repr(row)
    assert not await service.pull()
    assert sum(path.endswith("/threads/t1") for path in google.calls) == 1


async def test_disconnect_while_rechecking_discards_old_notification(service, clock):
    gid = await grant(service, clock, "gmail")
    mail = service.connectors.gmail
    mail.fail = gmail.GmailError("暂时无法连接")
    await service.create(gid, **clock.window())
    clock.advance(60)
    await service.scan()
    [pending] = await service.list()
    assert pending["status"] == "unknown" and pending["state"] == "pending"
    mail.reading.clear()
    mail.fail = None
    clock.advance(20)
    taking = asyncio.create_task(service.pull())
    await asyncio.wait_for(mail.reading.wait(), 2)
    cid = next(iter(mail.accounts))
    disconnect = asyncio.create_task(service.connectors.disconnect(cid))
    async with asyncio.timeout(3):
        while (await service.list())[0]["state"] != "finished":
            await asyncio.sleep(0.02)
    mail.finish.set()
    await disconnect
    assert not await taking
    [finished] = await service.list()
    assert finished["delivery"] == "cancelled" and finished["stop_reason"] == "revoked"
    assert finished["observed_at"] == pending["observed_at"]
    assert not await service.pull()


async def test_pending_cannot_be_delivered_after_window(service, clock):
    gid = await grant(service, clock)
    await service.create(gid, **clock.window(60, 65))
    clock.advance(60)
    await service.scan()
    clock.advance(5)
    assert not await service.pull()
    [item] = await service.list()
    assert (item["delivery"], item["stop_reason"]) == ("cancelled", "missed")


async def test_count_all_due_opportunities_including_no_scan(service, tmp_path, clock):
    """固定六次约定的独立预期。故意留一次超时、一次根本没有唤醒。"""
    gid = await grant(service, clock)
    path = tmp_path / "PRIVATE-name.txt"
    expected = ["remind", "silent", "unknown", "remind", "remind", "remind"]
    for n in range(1, len(expected) + 1):
        await service.create(gid, **clock.window(60 * n, 60 * n + 45))

    sent = []
    for n, delay in enumerate((60, 60, 60, 80, 90)):
        clock.advance(delay)
        if n == 1:
            path.write_bytes(b"READY")
        if n == 2:
            service.connectors.root = tmp_path / "offline"
        if n == 3:
            service.connectors.root = tmp_path
            path.write_bytes(b"")
        await service.scan()
        for note in await service.pull():
            sent.append(note["mandate_id"])
            await service.ack(note["notification_id"])
        assert not await service.pull()
    clock.advance(60)
    rows = await service.opportunities()
    assert len(rows) == len(expected)
    assert rows[-2]["stop_reason"] == "missed"
    assert rows[-1]["started_at"] is None and rows[-1]["state"] == "scheduled"
    assert not any(
        row["status"] == "satisfied"
        for row, goal in zip(rows, expected, strict=True)
        if goal != "silent"
    )
    assert rows[1]["id"] not in sent and rows[1]["status"] == "satisfied"
    assert rows[2]["id"] in sent and rows[2]["status"] == "unknown"
    assert len(sent) == len(set(sent)) == 3
    wanted = [r for r, goal in zip(rows, expected, strict=True) if goal == "remind"]
    received = [r for r in wanted if r["delivery"] == "acknowledged"]
    assert len(wanted) == 4 and len(received) == 2
    assert sum(r["late"] for r in received) == 1
