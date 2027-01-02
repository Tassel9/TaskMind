"""End-to-end account boundaries over the production server transport."""

import asyncio
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings
from app.models.registry import ModelAdapterRegistry
from app.models.types import Message, ModelResponse
from app.server.governed.app import create_server
from app.server.governed.identity import IdentityStore
from app.server.rpc import RESOURCE_NOT_FOUND, RpcErrorCode

_PASSWORD = "sample-test-only"
_CONVERSATION = "weekly"


class _Writer(ModelAdapter):
    def __init__(self, config):
        super().__init__(config)
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        return ModelResponse(
            id="reply",
            provider=self.provider,
            model=self.default_model,
            message=Message(role="assistant", content="Synthetic weekly report"),
        )

    async def close(self):
        pass


def _app(root):
    settings = ModelSettings(_env_file=None, openai_api_key="offline")
    registry = ModelAdapterRegistry(settings)
    model = _Writer(settings.provider_config("openai"))
    registry.register("openai", lambda _: model, replace=True)
    return create_server(root, registry=registry, provider="openai"), model


@pytest.fixture
def users(tmp_path):
    store = IdentityStore(tmp_path / "accounts.sqlite3")
    store.bootstrap("admin", _PASSWORD)
    store.create_user("alice", _PASSWORD)
    return store


def _login(client, username):
    response = client.post(
        "/auth/login", json={"username": username, "password": _PASSWORD}
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["user"]["username"] == username
    return {"Authorization": "Bearer " + body["access_token"]}


def _call(socket, method, **params):
    key = uuid4().hex
    socket.send_json({"jsonrpc": "2.0", "id": key, "method": method, "params": params})
    events = []
    while True:
        frame = socket.receive_json()
        if "id" in frame:
            assert frame["id"] == key
            return frame, events
        events.append(frame)


def _create(socket, description="draft"):
    result, events = _call(
        socket,
        "task.create",
        title="Weekly",
        conversation_id=_CONVERSATION,
        description=description,
    )
    task = result["result"]["task"]
    assert [e["method"] for e in events] == ["task.created"]
    assert events[0]["params"]["task"]["id"] == task["id"]
    return task["id"]


def test_reject_anonymous_desktop_tokens_and_invalid_logins(tmp_path, users):
    with TestClient(create_server(tmp_path)) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/auth/me").status_code == 401
        assert client.get("/artifacts/abc/content").status_code == 401
        assert client.get("/computer/screenshots/test.png").status_code == 404
        assert client.post("/auth/logout").status_code == 401
        bad = client.post(
            "/auth/login", json={"username": "admin", "password": "incorrect-test"}
        )
        unknown = client.post(
            "/auth/login", json={"username": "unknown", "password": _PASSWORD}
        )
        assert bad.status_code == unknown.status_code == 401
        assert bad.json() == unknown.json()
        malformed = client.post("/auth/login", json={"password": _PASSWORD})
        assert malformed.status_code == 400 and _PASSWORD not in malformed.text
        headers = _login(client, "alice")
        token = headers["Authorization"].split()[1]
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect(
                f"/rpc?token={token}", headers={"x-taskmind-desktop": token}
            ),
        ):
            pytest.fail("expected unauthenticated handshake to fail")
        with client.websocket_connect("/rpc", headers=headers) as socket:
            assert _call(socket, "agent.list")[0]["result"] == {"agents": []}
            for method in (
                "workspace.switch",
                "system.restart",
                "artifact.save",
                "conversation.send",
                "computer.observe",
                "modelSettings.get",
            ):
                reply, _ = _call(socket, method)
                assert reply["error"]["code"] == RpcErrorCode.METHOD_NOT_FOUND
            reply, _ = _call(
                socket,
                "task.create",
                title="Weekly",
                conversation_id="a",
                workspace_id="client-chosen",
            )
            assert reply["error"]["code"] == RpcErrorCode.INVALID_PARAMS


def test_same_name_tasks_events_approvals_and_downloads(tmp_path, users):
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        alice = _login(client, "alice")
        admin = _login(client, "admin")
        a = client.get("/auth/me", headers=alice).json()
        b = client.get("/auth/me", headers=admin).json()
        assert b["is_admin"] and not a["is_admin"]
        assert a["workspace_id"] != b["workspace_id"]
        with (
            client.websocket_connect("/rpc", headers=alice) as first,
            client.websocket_connect("/rpc", headers=admin) as second,
        ):
            task_id = _create(first, "private draft")
            other_id = _create(second, "other draft")
            assert task_id != other_id
            for sock, expected in ((first, task_id), (second, other_id)):
                response, events = _call(sock, "task.list", conversation_id="weekly")
                assert not events
                assert [t["id"] for t in response["result"]["tasks"]] == [expected]
            for method in (
                "task.get",
                "task.plan_accept",
                "task.plan_reject",
                "agent.run",
            ):
                result, _ = _call(second, method, task_id=task_id)
                assert result["error"]["code"] == RESOURCE_NOT_FOUND
            assert "error" in _call(first, "agent.run", task_id=task_id)[0]
            assert not model.requests

            async def seed_approval():
                user = users.authenticate(alice["Authorization"].split()[1])
                space = await app.state.workspaces.get(user)
                return await space.approval_store.create(
                    run_id=None,
                    conversation_id="weekly",
                    tool_name="publish",
                    tool_call_id="c1",
                )

            approval = client.portal.call(seed_approval)
            for method in ("approval.get", "approval.approve", "approval.deny"):
                assert "error" in _call(second, method, approval_id=approval.id)[0]
            assert _call(second, "approval.list")[0]["result"]["count"] == 0
            accepted, _ = _call(first, "approval.approve", approval_id=approval.id)
            assert accepted["result"]["approval"]["status"] == "approved"
            assert (
                "error" in _call(first, "approval.approve", approval_id=approval.id)[0]
            )

            _call(first, "task.plan_accept", task_id=task_id)
            result, events = _call(first, "agent.run", task_id=task_id)
            assert result["result"]["task"]["status"] == "completed"
            assert any(e["method"] == "artifact.created" for e in events)
            item = result["result"]["artifact_id"]
            assert len(model.requests) == 1 and not model.requests[0].tools
            assert "other draft" not in str(model.requests)
            assert "error" in _call(first, "agent.run", task_id=task_id)[0]
            assert len(model.requests) == 1
            reply, events = _call(second, "artifact.get", id=item)
            assert not events and reply["error"]["code"] == RESOURCE_NOT_FOUND
            assert _call(second, "artifact.list")[0]["result"]["count"] == 0
            url = f"/artifacts/{item}/content"
            assert client.get(url, headers=admin).status_code == 404
            assert client.get(url).status_code == 401
            download = client.get(url, headers=alice)
            assert download.status_code == 200
            assert download.content == b"Synthetic weekly report"
            assert download.headers["cache-control"] == "no-store"

    # The same account maps to the same store after a server restart.
    with TestClient(create_server(tmp_path)) as client:
        new = _login(client, "alice")
        assert client.get(url, headers=new).content == b"Synthetic weekly report"
        with client.websocket_connect("/rpc", headers=new) as socket:
            reply, _ = _call(socket, "task.get", task_id=task_id)
            assert reply["result"]["task"]["status"] == "completed"
        assert client.get(url, headers=admin).status_code == 404


def test_revoke_live_connections_and_isolate_sessions(tmp_path, users):
    with TestClient(create_server(tmp_path)) as client:
        first = _login(client, "alice")
        second = _login(client, "alice")
        with (
            client.websocket_connect("/rpc", headers=first) as subscriber,
            client.websocket_connect("/rpc", headers=second) as creator,
        ):
            item = _create(creator)
            assert subscriber.receive_json()["params"]["task"]["id"] == item
            assert client.post("/auth/logout", headers=first).status_code == 204
            with pytest.raises(WebSocketDisconnect):
                subscriber.receive_json()
            assert client.get("/auth/me", headers=first).status_code == 401
            assert client.get("/auth/me", headers=second).status_code == 200
            users.disable("alice")
            assert client.get("/auth/me", headers=second).status_code == 401
            with pytest.raises(WebSocketDisconnect):
                _call(creator, "task.get", task_id=item)
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect("/rpc", headers=first),
        ):
            pytest.fail("revoked session reconnected")


def test_desktop_command_only_accepts_loopback():
    from app.server.__main__ import _parser

    assert _parser().parse_args([]).host == "127.0.0.1"
    with pytest.raises(SystemExit):
        _parser().parse_args(["--host", "0.0.0.0"])


def test_expired_session_cannot_receive_an_already_queued_event(
    tmp_path, users, monkeypatch
):
    from app.server.governed import identity

    now = identity.time()
    monkeypatch.setattr(identity, "time", lambda: now)
    app = create_server(tmp_path)
    with TestClient(app) as client:
        headers = _login(client, "alice")
        principal = users.authenticate(headers["Authorization"].split()[1])
        with client.websocket_connect("/rpc", headers=headers) as socket:
            _call(socket, "agent.list")

            async def expire_queued():
                nonlocal now
                space = await app.state.workspaces.get(principal)
                # No await between enqueue and the time change. Verify the
                # writer discards the queued notification on its next turn.
                (peer,) = space.hub._connections
                await peer.send_notification("task.created", {"private": True})
                now += 13 * 3600

            client.portal.call(expire_queued)
            with pytest.raises(WebSocketDisconnect):
                socket.receive_json()


def test_session_revoked_after_claim_does_not_reach_provider(
    tmp_path, users, monkeypatch
):
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        first = _login(client, "alice")
        token = first["Authorization"].split()[1]
        second = _login(client, "alice")
        principal = users.authenticate(token)
        space = client.portal.call(app.state.workspaces.get, principal)
        claim = space.task_store.attach_run

        async def revoke(*args):
            task = await claim(*args)
            users.logout(token)
            return task

        monkeypatch.setattr(space.task_store, "attach_run", revoke)
        with client.websocket_connect("/rpc", headers=first) as socket:
            task = _create(socket)
            _call(socket, "task.plan_accept", task_id=task)
            with pytest.raises(WebSocketDisconnect):
                _call(socket, "agent.run", task_id=task)
        assert not model.requests
        with client.websocket_connect("/rpc", headers=second) as fresh:
            response, _ = _call(fresh, "task.get", task_id=task)
            assert response["result"]["task"]["status"] == "failed"


def test_duplicate_dispatch_and_provider_failure_are_bounded(
    tmp_path, users, monkeypatch
):
    app, model = _app(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()

    async def fail(request):
        model.requests.append(request)
        started.set()
        await asyncio.wait_for(release.wait(), timeout=10)
        raise RuntimeError("synthetic-provider-private-data")

    monkeypatch.setattr(model, "complete", fail)
    with TestClient(app) as client:
        headers = _login(client, "alice")
        with (
            client.websocket_connect("/rpc", headers=headers) as first,
            client.websocket_connect("/rpc", headers=headers) as other,
        ):
            task = _create(first)
            _call(first, "task.plan_accept", task_id=task)
            first.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": "writer",
                    "method": "agent.run",
                    "params": {"task_id": task},
                }
            )
            client.portal.call(asyncio.wait_for, started.wait(), 10)
            try:
                assert "error" in _call(other, "agent.run", task_id=task)[0]
            finally:
                client.portal.call(release.set)
            while True:
                frame = first.receive_json()
                assert "synthetic-provider-private-data" not in str(frame)
                if frame.get("id") == "writer":
                    assert "error" in frame
                    break
            assert len(model.requests) == 1
            response, _ = _call(other, "task.get", task_id=task)
            assert response["result"]["task"]["status"] == "failed"
            assert not _call(other, "artifact.list")[0]["result"]["artifacts"]
