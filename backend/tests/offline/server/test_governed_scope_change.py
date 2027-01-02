"""Late HTTP replies belong to the original workspace, not the next one."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app.server.governed import identity
from app.server.governed.identity import IdentityStore
from tests.offline.server.test_governed_jobs import decide, rpc, submit, wait_status
from tests.offline.server.test_governed_server import _PASSWORD, _app, _login


@pytest.mark.parametrize(
    "phase,change,expected",
    [
        ("dispatch", "remove", 403),
        ("reply", "remove", 403),
        ("reply", "role", 403),
        ("download", "remove", 403),
        ("reply", "logout", 401),
        ("reply", "disable", 401),
        ("reply", "service", 401),
    ],
)
def test_late_workspace_response_distinguishes_revocation_from_logout(
    tmp_path, monkeypatch, phase, change, expected
):
    monkeypatch.setattr(identity, "_ROUNDS", 1)
    store = IdentityStore(tmp_path / "accounts.sqlite3")
    store.bootstrap("owner", _PASSWORD)
    store.create_user("member", _PASSWORD)
    app, _ = _app(tmp_path)
    with TestClient(app) as client:
        owner, personal = _login(client, "owner"), _login(client, "member")

        def join(name):
            team = rpc(client, owner, "team.create", name=name)["result"]["team"]
            scope = {"X-TaskMind-Workspace": team["workspace_id"]}
            assert "result" in rpc(
                client,
                owner | scope,
                "team.set_member",
                username="member",
                role="runner",
            )
            return scope

        first, second = join("first"), join("second")
        manager = owner | first
        if change == "service":
            credential = rpc(client, manager, "team.service_create", name="report")[
                "result"
            ]
            personal = {"Authorization": "Bearer " + credential["token"]}
        previous = personal | first
        request = {"jsonrpc": "2.0", "id": 1, "method": "job.list", "params": {}}
        started, resume = Event(), Event()

        def hold():
            started.set()
            assert resume.wait(10)

        def post():
            return client.post("/rpc", headers=previous, json=request)

        spaces = app.state.workspaces
        workspace = first["X-TaskMind-Workspace"]
        if phase == "dispatch":
            get = spaces.get

            async def hold_before_dispatch(user):
                space = await get(user)
                if user.workspace_id == workspace and user.username == "member":
                    await asyncio.to_thread(hold)
                return space

            monkeypatch.setattr(spaces, "get", hold_before_dispatch)
        elif phase == "download":
            job = submit(client, manager)["id"]
            wait_status(client, manager, job, "pending")
            published = decide(client, manager, job, "approve-output")["result"]["job"]
            path = f"/artifacts/{published['artifact_id']}/content"
            user = store.authenticate(personal["Authorization"].split()[1], workspace)
            service = client.portal.call(spaces.get, user).artifact_service
            read = service.read_managed

            def held_read(*args, **kwargs):
                data = read(*args, **kwargs)
                hold()
                return data

            monkeypatch.setattr(service, "read_managed", held_read)
        else:
            journal = app.state.jobs.db
            listing = journal.list

            def held_list(user):
                jobs = listing(user)
                if user.workspace_id == workspace:
                    hold()
                return jobs

            monkeypatch.setattr(journal, "list", held_list)

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = (
                pool.submit(client.get, path, headers=previous)
                if phase == "download"
                else pool.submit(post)
            )
            try:
                assert started.wait(8)
                if change != "service":
                    assert "result" in rpc(client, personal | second, "job.list")
                if change == "remove":
                    assert "result" in rpc(
                        client, manager, "team.remove", username="member"
                    )
                elif change == "role":
                    assert "result" in rpc(
                        client,
                        manager,
                        "team.set_member",
                        username="member",
                        role="viewer",
                    )
                elif change == "logout":
                    assert (
                        client.post("/auth/logout", headers=personal).status_code == 204
                    )
                elif change == "disable":
                    store.disable("member")
                else:
                    assert "result" in rpc(
                        client,
                        manager,
                        "team.service_revoke",
                        username=credential["username"],
                    )
            finally:
                resume.set()
            response = pending.result(timeout=8)

        assert response.status_code == expected
        assert response.headers["cache-control"] == "no-store"
        if expected == 403:
            assert response.json() == {"detail": "Workspace unavailable"}
            assert client.get("/auth/me", headers=personal).status_code == 200
            assert "result" in rpc(client, personal | second, "job.list")
        else:
            assert response.headers["www-authenticate"] == "Bearer"
            assert client.get("/auth/me", headers=personal).status_code == 401
