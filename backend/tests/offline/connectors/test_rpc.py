"""Host 入口集成测试。只在临时库和临时工作区内运行。"""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from app.server.desktop_session import desktop_token
from tests.offline.connectors.test_service import MailFixture
from tests.offline.server.test_agent_server import (
    _require_result,
    _rpc_call,
    make_app,  # noqa: F401
)


def test_token_cleanup_and_rotation(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    token_file = tmp_path / "TaskMind/sessions/8011.token"
    with desktop_token("0.0.0.0", 8011) as disabled:
        assert disabled is None and not token_file.exists()
    with desktop_token("127.0.0.1", 8011) as first:
        assert token_file.read_text() == first
    assert not token_file.exists()
    with desktop_token("127.0.0.1", 8011) as second:
        assert first != second


def test_desktop_authorization_and_file_roundtrip(make_app, tmp_path):  # noqa: F811
    app, application, adapter = make_app()
    application.connectors.root = tmp_path
    application.connectors.qqmail = MailFixture()
    token = "a" * 64
    app.state.desktop_token = token
    headers = {"origin": "http://127.0.0.1:5173", "X-TaskMind-Desktop": token}
    connect = {"provider": "workspace", "confirmed": True}
    with TestClient(app, client=("127.0.0.1", 10023)) as client:
        for bad in (
            {},
            {"origin": "null"},
            {**headers, "origin": "https://other.test"},
            {**headers, "X-TaskMind-Desktop": "wrong"},
        ):
            with client.websocket_connect("/rpc", headers=bad) as ws:
                assert "error" in _rpc_call(ws, 1, "connections.list")[0]
                assert "error" in _rpc_call(ws, 2, "connections.start", connect)[0]
        with client.websocket_connect("/rpc", headers=headers) as ws:

            def call(method, params=None):
                result, notices = _rpc_call(ws, 1, method, params)
                assert not notices
                return _require_result(result)

            assert not call("connections.list")["connections"]
            for invalid in (False, 1, "true"):
                data = dict(connect, confirmed=invalid)
                assert "error" in _rpc_call(ws, 2, "connections.start", data)[0]
            cid = call("connections.start", connect)["connection_id"]
            grant = {
                "connection_id": cid,
                "path": "材料.pdf",
                "background": False,
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                "confirmed": True,
            }
            gid = call("grants.create", grant)
            result = call("resources.observe", gid)
            assert result["status"] == "unsatisfied"
            (tmp_path / "材料.pdf").write_bytes(b"test")
            result = call("resources.observe", gid)
            assert result["status"] == "satisfied"
            assert result["size_bytes"] == 4
            record = call("connections.list")["connections"][0]["grants"][0]
            assert record["latest"] == result
            assert call("grants.revoke", gid)["ok"]
            assert "error" in _rpc_call(ws, 3, "resources.observe", gid)[0]
            call("connections.disconnect", {"connection_id": cid, "confirmed": True})
            assert not call("connections.list")["connections"]
        assert adapter.requests == []


def test_qqmail_desktop_only_roundtrip(make_app):  # noqa: F811
    app, application, adapter = make_app()
    mail = application.connectors.qqmail = MailFixture()
    mail.finish.set()
    token = "a" * 64
    app.state.desktop_token = token
    headers = {"origin": "http://127.0.0.1:5173", "X-TaskMind-Desktop": token}
    connect = {"provider": "qqmail", "confirmed": True}
    with TestClient(app, client=("127.0.0.1", 10023)) as client:
        with client.websocket_connect("/rpc") as ws:
            assert "error" in _rpc_call(ws, 1, "connections.start", connect)[0]
        with client.websocket_connect("/rpc", headers=headers) as ws:

            def call(method, **params):
                result, notices = _rpc_call(ws, 1, method, params)
                assert not notices
                return _require_result(result)

            assert {
                "id": "qqmail",
                "name": "QQ 邮箱",
                "unavailable_reason": None,
            } in call("connections.list")["providers"]
            for bad in (dict(connect, confirmed=False), dict(connect, code="fixture")):
                assert "error" in _rpc_call(ws, 2, "connections.start", bad)[0]
            conn = call("connections.start", **connect)
            (choice,) = call("resources.recent", **conn, confirmed=True)["candidates"]
            grant = call(
                "grants.create",
                **conn,
                selection_id=choice["selection_id"],
                expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                background=True,
                confirmed=True,
            )
            assert call("resources.observe", **grant)["status"] == "satisfied"
            assert "PRIVATE" not in str(call("connections.list"))
            call("connections.disconnect", **conn, confirmed=True)
            assert not mail.accounts and not call("connections.list")["connections"]
        assert not adapter.requests
