"""Use the production bearer/session transport with an offline writer."""

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.server.governed import identity
from app.server.governed.identity import IdentityStore
from tests.offline.server.test_governed_jobs import decide, rpc, submit, wait_status
from tests.offline.server.test_governed_server import _PASSWORD, _app, _call, _login


def test_team_scope_over_http_websocket_and_download(tmp_path, monkeypatch):
    monkeypatch.setattr(identity, "_ROUNDS", 1)
    store = IdentityStore(tmp_path / "accounts.sqlite3")
    store.bootstrap("admin", _PASSWORD)
    for name in ("author", "checker"):
        store.create_user(name, _PASSWORD)
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        admin = _login(client, "admin")
        author = _login(client, "author")
        checker = _login(client, "checker")
        team = rpc(client, author, "team.create", name="alpha")["result"]["team"]
        scope = {"X-TaskMind-Workspace": team["workspace_id"]}
        owner = author | scope
        other = admin | scope
        assert client.get("/auth/me", headers=other).status_code == 403
        for name, role in (("admin", "runner"), ("checker", "approver")):
            assert rpc(client, owner, "team.set_member", username=name, role=role)[
                "result"
            ]["ok"]
        assert not client.get("/auth/me", headers=other).json()["is_admin"]
        assert "error" in rpc(client, other, "writer.memory.get")
        assert "error" in rpc(client, other, "agent.run", title="wrong route")
        assert "error" in rpc(
            client,
            other,
            "job.submit",
            request_key="grant-device",
            title="local",
            grant_id="personal",
        )
        job = submit(client, other)["id"]
        wait_status(client, owner, job, "pending")
        assert len(model.requests) == 1
        assert "error" in decide(client, other, job, "same-runner")
        assert "error" in decide(client, checker, job, "wrong-space")
        assert "error" in rpc(client, author, "job.get", job_id=job)
        assert rpc(client, admin, "job.list")["result"]["jobs"] == []
        item = decide(client, checker | scope, job, "approval-key")["result"]["job"]
        link = f"/artifacts/{item['artifact_id']}/content"
        assert client.get(link, headers=owner).content == b"Synthetic weekly report"
        assert client.get(link, headers=admin).status_code == 404
        with client.websocket_connect("/rpc", headers=other) as socket:
            assert (
                _call(socket, "job.get", job_id=job)[0]["result"]["job"]["status"]
                == "completed"
            )
            assert rpc(client, owner, "team.remove", username="admin")["result"]["ok"]
            assert client.get(link, headers=other).status_code == 403
            assert client.get("/auth/me", headers=admin).status_code == 200
            with pytest.raises(WebSocketDisconnect):
                _call(socket, "job.list")
        assert rpc(client, owner, "team.transfer", username="checker")["result"]["ok"]
        assert client.get("/auth/me", headers=owner).json()["role"] == "admin"
