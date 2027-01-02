"""Writer preferences stay private and enter a model request only by explicit input."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.server.governed import maintenance
from app.server.governed.identity import IdentityStore
from app.server.rpc import INVALID_STATE, RpcErrorCode
from tests.offline.server.test_governed_jobs import rpc, submit, wait_status
from tests.offline.server.test_governed_server import _PASSWORD, _app, _call, _login

_GET = "writer.memory.get"
_SET = "writer.memory.set"
_EMPTY = {"revision": 0, "text": ""}


@pytest.fixture
def accounts(tmp_path):
    store = IdentityStore(tmp_path / "accounts.sqlite3")
    store.bootstrap("admin", _PASSWORD)
    store.create_user("alice", _PASSWORD)
    return store


def test_preferences_are_private_even_for_admin_and_survive_restart(tmp_path, accounts):
    app, _ = _app(tmp_path)
    with TestClient(app) as client:
        alice, admin = _login(client, "alice"), _login(client, "admin")
        assert rpc(client, alice, _GET)["result"] == _EMPTY
        member = rpc(client, alice, _SET, revision=0, text="保留原始数据单位")["result"]
        assert member == {"revision": 1, "text": "保留原始数据单位"}
        assert rpc(client, admin, _GET)["result"] == _EMPTY
        private = {"revision": 1, "text": "列出风险和下一步"}
        with client.websocket_connect("/rpc", headers=admin) as socket:
            reply, _ = _call(socket, _SET, revision=0, text=private["text"])
            assert reply["result"] == private

        # Both revisions are valid, so a stale write cannot mask a missing scope check.
        for actor, target in ((admin, alice), (alice, admin)):
            other = client.get("/auth/me", headers=target).json()
            for field in ("user_id", "workspace_id"):
                address = {field: other[field]}
                read = rpc(client, actor, _GET, **address)
                write = rpc(
                    client, actor, _SET, revision=1, text="overwrite", **address
                )
                for reply in (read, write):
                    assert reply["error"]["code"] == RpcErrorCode.INVALID_PARAMS

        assert rpc(client, alice, _GET)["result"] == member
        assert rpc(client, admin, _GET)["result"] == private

    with TestClient(_app(tmp_path)[0]) as client:
        alice, admin = _login(client, "alice"), _login(client, "admin")
        assert rpc(client, alice, _GET)["result"] == member
        assert rpc(client, admin, _GET)["result"] == private
        cleared = rpc(client, alice, _SET, revision=1, text="")["result"]
        assert cleared == {"revision": 2, "text": ""}
        assert "error" in rpc(client, alice, _SET, **member)
        assert rpc(client, admin, _GET)["result"] == private

    with TestClient(_app(tmp_path)[0]) as client:
        assert rpc(client, _login(client, "alice"), _GET)["result"] == cleared


def test_offline_restore_preserves_personal_preferences_but_revokes_sessions(
    tmp_path, tmp_path_factory, accounts
):
    transfer = tmp_path_factory.mktemp("transfer")
    archive, restored = transfer / "snapshot", transfer / "restored"
    preferences = {"admin": "管理摘要", "alice": "按原单位列明数据"}
    sessions = {}
    with TestClient(_app(tmp_path)[0]) as client:
        for name, text in preferences.items():
            sessions[name] = _login(client, name)
            saved = rpc(client, sessions[name], _SET, revision=0, text=text)
            assert saved["result"] == {"revision": 1, "text": text}

    maintenance.backup(tmp_path, archive)
    maintenance.restore(archive, restored)
    with TestClient(_app(restored)[0]) as client:
        for name, text in preferences.items():
            assert client.get("/auth/me", headers=sessions[name]).status_code == 401
            saved = rpc(client, _login(client, name), _GET)
            assert saved["result"] == {"revision": 1, "text": text}


def test_two_sessions_cannot_overwrite_the_same_revision(tmp_path, accounts):
    with TestClient(_app(tmp_path)[0]) as client:
        sessions = [_login(client, "alice") for _ in range(2)]
        for headers in sessions:
            assert rpc(client, headers, _GET)["result"] == _EMPTY

        def save(i):
            return rpc(client, sessions[i], _SET, revision=0, text=f"choice-{i}")

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(save, range(2)))
        (winner,) = [i for i, reply in enumerate(replies) if "result" in reply]
        assert replies[1 - winner]["error"]["code"] == INVALID_STATE
        expected = {"revision": 1, "text": f"choice-{winner}"}
        assert replies[winner]["result"] == expected
        for headers in sessions:
            assert rpc(client, headers, _GET)["result"] == expected


def test_length_is_counted_in_characters_and_rejected_update_preserves_revision(
    tmp_path, accounts
):
    with TestClient(_app(tmp_path)[0]) as client:
        alice = _login(client, "alice")
        text = "文" * 1000
        saved = rpc(client, alice, _SET, revision=0, text=text)["result"]
        assert saved == {"revision": 1, "text": text}
        for params in (
            {"revision": 1, "text": text + "字"},
            {"text": ""},
            {"revision": 1},
        ):
            reply = rpc(client, alice, _SET, **params)
            assert reply["error"]["code"] == RpcErrorCode.INVALID_PARAMS
        assert rpc(client, alice, _GET)["result"] == saved


def test_disabled_account_cannot_read_or_change_preferences(tmp_path, accounts):
    with TestClient(_app(tmp_path)[0]) as client:
        alice = _login(client, "alice")
        assert "result" in rpc(client, alice, _SET, revision=0, text="private notes")
        accounts.disable("alice")
        for method, params in ((_GET, {}), (_SET, {"revision": 1, "text": ""})):
            response = client.post(
                "/rpc",
                headers=alice,
                json={"id": 1, "jsonrpc": "2.0", "method": method, "params": params},
            )
            assert response.status_code == 401
            assert "private notes" not in response.text


def test_job_sends_only_explicit_description_without_automatic_preferences(
    tmp_path, accounts
):
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        alice, admin = _login(client, "alice"), _login(client, "admin")
        for headers, text in (
            (alice, "member-private-style"),
            (admin, "admin-private-style"),
        ):
            assert "result" in rpc(client, headers, _SET, revision=0, text=text)
        description = "Use the manually selected format."
        job = submit(client, alice, title="Weekly", description=description)
        wait_status(client, alice, job["id"], "pending")
        (request,) = model.requests
        assert [m.content for m in request.messages if m.role == "user"] == [
            f"Weekly\n{description}"
        ]
        payload = request.model_dump_json()
        assert "member-private-style" not in payload
        assert "admin-private-style" not in payload
