"""Desktop setup uses a memory vault, simulated IMAP and a temporary Host."""

import asyncio
import json
import threading
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.connectors import qqmail
from app.connectors.gmail import GmailError
from app.connectors.qqmail_auth import PENDING, Login
from app.connectors.service import ConnectorService
from app.server.rpc.methods.connectors import BindQQ
from app.server.rpc.protocol import parse_message
from tests.offline.connectors.test_qqmail import LOGIN, Mailbox
from tests.offline.server.test_agent_server import (
    _require_result,
    _rpc_call,
    make_app,  # noqa: F401
)

TOKEN = "a" * 64
HEADERS = {"origin": "http://127.0.0.1:5173", "X-TaskMind-Desktop": TOKEN}
METHOD = "connections.bindQQ"
DATA = {"account": LOGIN.account, "code": LOGIN.code, "confirmed": True}


@pytest.fixture
def desktop(make_app, monkeypatch):  # noqa: F811
    app, application, adapter = make_app()
    app.state.desktop_token = TOKEN
    box = Mailbox()
    box.vault.delete(PENDING)
    box.vault.write = Mock(wraps=box.vault.write)
    monkeypatch.setattr(qqmail, "open_mailbox", box.open)
    application.connectors.qqmail = qqmail.QQMailProvider(vault=box.vault)
    with TestClient(app, client=("127.0.0.1", 10023)) as client:
        yield client, box, application.connectors.store.database
    assert not adapter.requests
    assert box.opened == box.closed


def request(ws, method, **params):
    result, notices = _rpc_call(ws, 1, method, params)
    assert not notices
    return _require_result(result)


def provider(ws):
    providers = request(ws, "connections.list")["providers"]
    return next(p for p in providers if p["id"] == "qqmail")


def test_direct_setup_skips_staging_and_never_logs_login(desktop, caplog):
    client, box, database = desktop
    with client.websocket_connect("/rpc", headers=HEADERS) as ws:
        assert provider(ws)["needs_setup"] is True
        result = request(ws, METHOD, **dict(DATA, account=" OWNER@QQ.COM "))
        assert set(result) == {"connection_id"}
        cid = result["connection_id"]
        box.vault.write.assert_called_once_with(cid, LOGIN)
        assert box.vault.data == {cid: LOGIN}
        assert box.folders == ["INBOX"] and not box.fetches
        assert not provider(ws).get("needs_setup")
        assert request(ws, "resources.recent", **result, confirmed=True)["candidates"]
        assert "error" in _rpc_call(ws, 2, METHOD, DATA)[0]
        assert box.vault.data == {cid: LOGIN}
        assert LOGIN.code.encode() not in database.read_bytes()
        request(ws, "connections.disconnect", **result, confirmed=True)
        assert not box.vault.data and provider(ws)["needs_setup"]
    assert LOGIN.account not in str(result) + caplog.text
    assert LOGIN.code not in str(result) + caplog.text


def test_existing_cli_setup_takes_precedence(desktop):
    client, box, _ = desktop
    box.vault.write(PENDING, LOGIN)
    with client.websocket_connect("/rpc", headers=HEADERS) as ws:
        assert not provider(ws).get("needs_setup")
        assert "error" in _rpc_call(ws, 1, METHOD, DATA)[0]
        assert not box.opened and box.vault.data == {PENDING: LOGIN}
        conn = request(ws, "connections.start", provider="qqmail", confirmed=True)
        assert box.vault.data == {conn["connection_id"]: LOGIN}


def test_direct_setup_rejects_untrusted_or_malformed_requests(desktop, caplog):
    client, box, _ = desktop
    replies = []
    for headers in ({}, {"origin": "null", "X-TaskMind-Approval": TOKEN}):
        with client.websocket_connect("/rpc", headers=headers) as ws:
            replies.append(_rpc_call(ws, 1, METHOD, DATA)[0])
    with client.websocket_connect("/rpc", headers=HEADERS) as ws:
        for changes in (
            {"confirmed": False},
            {"confirmed": 1},
            {"code": "short"},
            {"account": "fixture@example.test"},
            {"account": 12345678},
            {"extra": LOGIN.code},
            {"code": LOGIN.code * 20},
        ):
            replies.append(_rpc_call(ws, 1, METHOD, DATA | changes)[0])
        assert not request(ws, "connections.list")["connections"]
    assert all("error" in response for response in replies)
    assert not box.opened and not box.vault.data
    assert LOGIN.account not in repr(replies) + caplog.text
    assert LOGIN.code not in repr(replies) + caplog.text


@pytest.mark.parametrize("error", [GmailError, RuntimeError])
def test_error_never_echoes_or_logs_credentials(desktop, caplog, monkeypatch, error):
    client, box, database = desktop

    def fail(login):
        raise error(f"{login.account}: {login.code}")

    monkeypatch.setattr(qqmail, "open_mailbox", fail)
    with client.websocket_connect("/rpc", headers=HEADERS) as ws:
        result, notices = _rpc_call(ws, 1, METHOD, DATA)
        assert "error" in result and not notices
        assert not request(ws, "connections.list")["connections"]
    assert not box.vault.data
    for secret in (LOGIN.account, LOGIN.code):
        assert secret not in repr(result) + caplog.text
        assert secret.encode() not in database.read_bytes()


def test_sensitive_request_repr():
    args = BindQQ.model_validate(DATA)
    params = {"method": METHOD, "jsonrpc": "2.0", "params": DATA}
    views = (
        repr(args),
        args.model_dump_json(),
        repr(parse_message(json.dumps(params))),
        repr(parse_message(json.dumps(params | {"id": 1}))),
    )
    for view in views:
        assert LOGIN.account not in view and LOGIN.code not in view


async def test_cancelled_desktop_login_cannot_write_late_credential(
    tmp_path, monkeypatch
):
    started, release = threading.Event(), threading.Event()
    box = Mailbox()
    box.vault.delete(PENDING)

    def delayed(login):
        assert login == Login("12345678@qq.com", LOGIN.code)
        started.set()
        release.wait(timeout=5)
        return box

    monkeypatch.setattr(qqmail, "open_mailbox", delayed)
    api = ConnectorService(
        tmp_path / "db", tmp_path, qqmail=qqmail.QQMailProvider(vault=box.vault)
    )
    await api.initialize()
    try:
        task = asyncio.create_task(api.bind_qq("12345678", "synthetic code test"))
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        api.close()
    assert not (await api.overview())["connections"] and not box.vault.data
