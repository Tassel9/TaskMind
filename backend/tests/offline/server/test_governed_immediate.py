"""Delivery rights after the server has already issued an immediate model call."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.server.governed import identity
from app.task import TaskStatus
from tests.offline.server.test_governed_jobs import rpc
from tests.offline.server.test_governed_server import (
    _PASSWORD,
    _app,
    _call,
    _create,
    _login,
)


@pytest.mark.parametrize("change", ["disable", "retire", "replace", "logout", "expire"])
def test_delivery_rechecks_account_and_revision_after_inference(
    tmp_path,
    monkeypatch,
    change,
):
    users = identity.IdentityStore(tmp_path / "accounts.sqlite3")
    users.bootstrap("admin", _PASSWORD)
    owner = users.create_user("alice", _PASSWORD)
    app, model = _app(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    complete = model.complete

    async def blocked(request):
        started.set()
        await asyncio.wait_for(release.wait(), 10)
        return await complete(request)

    monkeypatch.setattr(model, "complete", blocked)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        headers = _login(client, "alice")
        admin = _login(client, "admin")
        space = client.portal.call(app.state.workspaces.get, owner)
        with client.websocket_connect("/rpc", headers=headers) as socket:
            task_id = _create(socket)
            assert "result" in _call(socket, "task.plan_accept", task_id=task_id)[0]

        pending = pool.submit(
            client.post,
            "/rpc",
            headers=headers,
            json={
                "id": 1,
                "jsonrpc": "2.0",
                "method": "agent.run",
                "params": {"task_id": task_id},
            },
        )
        try:
            client.portal.call(asyncio.wait_for, started.wait(), 10)
            if change == "disable":
                users.disable("alice")
            elif change == "retire":
                version = rpc(client, admin, "agent.list")["result"]["agents"][0]
                result = rpc(client, admin, "agent.disable", version=version["version"])
                assert "result" in result
            elif change == "replace":
                draft = rpc(client, admin, "agent.draft", prompt="New prompt")
                result = rpc(
                    client,
                    admin,
                    "agent.publish",
                    version=draft["result"]["version"],
                )
                assert "result" in result
            elif change == "logout":
                assert client.post("/auth/logout", headers=headers).status_code == 204
            else:
                later = identity.time() + 13 * 3600
                monkeypatch.setattr(identity, "time", lambda: later)
        finally:
            client.portal.call(release.set)

        response = pending.result(timeout=10)
        if change in {"disable", "logout", "expire"}:
            assert response.status_code == 401
        else:
            assert response.status_code == 200 and "error" in response.json()
        task = client.portal.call(space.task_store.get, task_id)
        artifacts = client.portal.call(space.artifact_store.list)
        assert len(model.requests) == 1
        if change in {"logout", "expire"}:
            # The accepted work belongs to the account. Only a fresh session
            # may receive its result, and a retry cannot trigger another call.
            assert task.status == TaskStatus.COMPLETED
            assert len(artifacts) == 1
            fresh = _login(client, "alice")
            url = f"/artifacts/{artifacts[0].id}/content"
            assert client.get(url, headers=headers).status_code == 401
            assert client.get(url, headers=fresh).content == b"Synthetic weekly report"
            assert "error" in rpc(client, fresh, "agent.run", task_id=task_id)
            assert len(model.requests) == 1
        else:
            assert task.status == TaskStatus.FAILED
            assert not artifacts
            assert not any(space.workspace_root.iterdir())
