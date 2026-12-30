"""连接生命周期、跨来源权限和数据最小化。"""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.connectors.gmail import GmailError
from app.connectors.service import ConnectorService
from app.connectors.store import ConnectorError


class MailFixture:
    unavailable_reason = None

    def __init__(self):
        self.login = "a@example.test"
        self.accounts = {}
        self.cleanup_fails = False
        self.fail = None
        self.reading = asyncio.Event()
        self.finish = asyncio.Event()
        self.calls = 0

    async def authorize(self, cid):
        self.accounts[cid] = self.login
        return self.login

    async def disconnect(self, cid):
        if self.cleanup_fails:
            raise GmailError("cleanup")
        self.accounts.pop(cid, None)

    async def recent(self, cid, account, guard):
        await guard()
        return [
            {
                "title": "PRIVATE-SUBJECT",
                "sender": "PRIVATE-SENDER",
                "thread_id": "thread",
                "message_id": "message",
                "received_at": "2026-12-28T08:30:00Z",
            }
        ]

    async def observe(self, cid, account, thread_id, message_id, guard):
        await guard()
        assert (account, thread_id, message_id) == (
            self.accounts[cid],
            "thread",
            "message",
        )
        self.calls += 1
        self.reading.set()
        if self.fail:
            raise self.fail
        await self.finish.wait()
        # 不合作的数据源在撤权后仍返回旧结果。保存必须再次检查。
        return {
            "status": "satisfied",
            "reason": "已看到直接回复",
            "raw": "PRIVATE-BODY",
            "token": "PRIVATE-TOKEN",
        }


def expiry():
    return datetime.now(UTC) + timedelta(hours=1)


@pytest.fixture
async def service(tmp_path: Path):
    api = ConnectorService(tmp_path / "db.sqlite", tmp_path, gmail=MailFixture())
    await api.initialize()
    yield api
    api.close()


async def pick(api, cid):
    choice = (await api.recent("window", cid))[0]
    assert set(choice) == {"selection_id", "title", "sender", "received_at"}
    return choice["selection_id"]


async def mail_grant(api, cid, *, background=True):
    return await api.create_grant(
        "window",
        cid,
        expires_at=expiry(),
        background=background,
        selection_id=await pick(api, cid),
    )


async def test_workspace_restart_scope_and_revoke(service, tmp_path):
    cid = await service.start("workspace")
    with pytest.raises(ConnectorError):
        await service.start("workspace")
    for path in ("../secret", ".env", "/outside"):
        with pytest.raises(ConnectorError):
            await service.create_grant(
                "s", cid, path=path, expires_at=expiry(), background=False
            )
    gid = await service.create_grant(
        "s", cid, path="登记表.pdf", expires_at=expiry(), background=False
    )
    with pytest.raises(ConnectorError):
        await service.observe(gid, background=True)
    assert (await service.observe(gid, background=False))["status"] == "unsatisfied"
    (tmp_path / "登记表.pdf").write_bytes(b"PRIVATE-FILE")
    result = await service.observe(gid, background=False)
    assert result["status"] == "satisfied" and result["size_bytes"] == 12
    restarted = ConnectorService(service.store.database, tmp_path)
    await restarted.initialize()
    saved = (await restarted.overview())["connections"][0]
    assert saved["grants"][0]["latest"] == result
    assert saved["last_checked_at"] == result["observed_at"]
    assert b"PRIVATE-FILE" not in service.store.database.read_bytes()
    await restarted.revoke(gid)
    with pytest.raises(ConnectorError):
        await service.observe(gid, background=False)
    await service.disconnect(cid)
    assert (await restarted.overview())["connections"] == []


async def test_selection_bound_to_connection_and_window_and_used_once(service):
    a = await service.start("gmail")
    sid = await pick(service, a)
    service.gmail.login = "b@example.test"
    b = await service.start("gmail")
    args = dict(selection_id=sid, expires_at=expiry(), background=True)
    for window, cid in (("other", a), ("window", b)):
        with pytest.raises(ConnectorError):
            await service.create_grant(window, cid, **args)
    gid = await service.create_grant("window", a, **args)
    with pytest.raises(ConnectorError):
        await service.create_grant("window", a, **args)
    service.gmail.finish.set()
    result = await service.observe(gid, background=True)
    assert result["status"] == "satisfied"
    assert "PRIVATE-" not in str(result)
    assert "PRIVATE-" not in str(await service.overview())
    assert b"PRIVATE-" not in service.store.database.read_bytes()
    gid_b = await mail_grant(service, b)
    await service.disconnect(a)
    assert (await service.observe(gid_b, background=True))["status"] == "satisfied"


async def test_cancel_selection_and_duplicate_auth_cleanup(service):
    cid = await service.start("gmail")
    with pytest.raises(ConnectorError):
        await service.start("gmail")
    assert list(service.gmail.accounts) == [cid]
    sid = await pick(service, cid)
    service.clear_session("window")
    with pytest.raises(ConnectorError):
        await service.create_grant(
            "window", cid, selection_id=sid, background=False, expires_at=expiry()
        )


@pytest.mark.parametrize("duration", [-1, 86400 * 31, None])
async def test_refuse_invalid_grant_expiration(service, duration):
    cid = await service.start("workspace")
    when = datetime.now(UTC) + timedelta(seconds=duration or 0)
    with pytest.raises(ConnectorError):
        await service.create_grant(
            "s",
            cid,
            path="a",
            background=True,
            expires_at=when if duration else when.replace(tzinfo=None),
        )


async def test_expired_grant_not_read(service, monkeypatch):
    cid = await service.start("gmail")
    gid = await mail_grant(service, cid)
    future = expiry() + timedelta(hours=1)
    monkeypatch.setattr("app.connectors.store.now", lambda: future)
    with pytest.raises(ConnectorError):
        await service.observe(gid, background=False)
    assert service.gmail.calls == 0
    assert not (await service.overview())["connections"][0]["grants"]


@pytest.mark.parametrize("disconnect", [True, False])
async def test_revoke_during_read_discards_late_result(service, disconnect):
    cid = await service.start("gmail")
    gid = await mail_grant(service, cid)
    task = asyncio.create_task(service.observe(gid, background=True))
    await asyncio.wait_for(service.gmail.reading.wait(), 2)
    if disconnect:
        cleanup = asyncio.create_task(service.disconnect(cid))
        async with asyncio.timeout(3):
            while (await service.store.connection(cid))["status"] == "connected":
                await asyncio.sleep(0.01)
    else:
        await service.revoke(gid)
    service.gmail.finish.set()
    with pytest.raises(ConnectorError):
        await task
    if disconnect:
        await cleanup
        assert not service.gmail.accounts
    with pytest.raises(ConnectorError):
        await service.observe(gid, background=True)
    assert service.gmail.calls == 1


async def test_cleanup_failure_keeps_access_blocked(service):
    cid = await service.start("gmail")
    gid = await mail_grant(service, cid)
    service.gmail.cleanup_fails = True
    with pytest.raises(GmailError):
        await service.disconnect(cid)
    view = (await service.overview())["connections"][0]
    assert view["status"] == "cleanup_required" and not view["grants"]
    with pytest.raises(ConnectorError):
        await service.observe(gid, background=False)
    service.gmail.cleanup_fails = False
    await service.disconnect(cid)
    assert not service.gmail.accounts


async def test_transient_error_unknown_then_reauth_invalidates(service):
    cid = await service.start("gmail")
    gid = await mail_grant(service, cid)
    service.gmail.fail = GmailError("暂时失联")
    assert (await service.observe(gid, background=True))["status"] == "unknown"
    service.gmail.fail = GmailError("授权失效", reauth=True)
    with pytest.raises(GmailError):
        await service.observe(gid, background=True)
    view = (await service.overview())["connections"][0]
    assert view["status"] == "reauth" and not view["grants"]
    assert view["last_checked_at"] is None
    with pytest.raises(ConnectorError):
        await service.observe(gid, background=True)


async def test_disconnect_cancels_pending_selection(service):
    cid = await service.start("gmail")
    sid = await pick(service, cid)
    await service.disconnect(cid)
    new_cid = await service.start("gmail")
    with pytest.raises(ConnectorError):
        await service.create_grant(
            "window", new_cid, selection_id=sid, expires_at=expiry(), background=True
        )


async def test_workspace_change_and_offline_are_visible(service, tmp_path):
    await service.start("workspace")
    new_root = tmp_path / "other"
    service.root = new_root
    unavailable = (await service.overview())["connections"][0]
    assert unavailable["status"] == "unavailable"
    new_root.mkdir()
    changed = (await service.overview())["connections"][0]
    assert changed["status"] == "reauth"
    assert "workspace_root" not in changed and "identity" not in changed
    service.root = tmp_path
    active = (await service.overview())["connections"][0]
    assert active["status"] == "connected"
    assert active["workspace_root"] == str(tmp_path)


async def test_concurrent_retry_same_grant_has_one_revocation(service):
    cid = await service.start("workspace")
    args = dict(path="same.pdf", expires_at=expiry(), background=False)
    created = await asyncio.gather(
        *(service.create_grant("s", cid, **args) for _ in range(3))
    )
    assert len(set(created)) == 1
    await service.revoke(created[0])
    assert not (await service.overview())["connections"][0]["grants"]


async def test_candidates_expire_after_sleep_even_before_timer_fires(
    service, monkeypatch
):
    cid = await service.start("gmail")
    sid = await pick(service, cid)
    future = datetime.now(UTC) + timedelta(minutes=4)
    monkeypatch.setattr("app.connectors.service.now", lambda: future)
    with pytest.raises(ConnectorError, match="超时"):
        await service.create_grant(
            "window", cid, selection_id=sid, expires_at=expiry(), background=True
        )
    assert not service._selections
