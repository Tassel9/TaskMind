"""Opt-in PostgreSQL cutover tests. Each promotion creates its own private schema."""

import asyncio
import hashlib
import os
import secrets
from time import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.server.governed import database, migration
from app.server.governed.identity import IdentityStore
from app.server.rpc import RpcErrorCode
from tests.offline.server.test_governed_device import _TEXT, _VERSION, _pair
from tests.offline.server.test_governed_jobs import decide, rpc, submit, wait_status
from tests.offline.server.test_governed_server import _PASSWORD, _app, _login

pytestmark = pytest.mark.skipif(
    not os.environ.get("TASKMIND_TEST_DATABASE_URL"),
    reason="requires a dedicated PostgreSQL test database",
)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "TASKMIND_DATABASE_URL", os.environ["TASKMIND_TEST_DATABASE_URL"]
    )
    source = tmp_path / "source"
    store = IdentityStore(source / "accounts.sqlite3")
    store.bootstrap("admin", _PASSWORD)
    store.create_user("alice", _PASSWORD)
    return source


def _reject(client, headers, method, **params):
    reply = rpc(client, headers, method, **params)
    assert reply["error"]["code"] != RpcErrorCode.INTERNAL_ERROR


def _grant(client, headers, mode="once"):
    key = secrets.token_urlsafe(32)
    params = _pair(key, int(time()) + 600)
    grant = rpc(client, headers, "device.pair", mode=mode, **params)["result"]["grant"]
    return dict(grant_id=grant["grant_id"], key=key)


def _approve(client, headers, job_id):
    wait_status(client, headers, job_id, "pending")
    job = decide(client, headers, job_id, uuid4().hex)["result"]["job"]
    assert job["status"] == "completed"
    return job["artifact_id"]


def _private_artifact(client, owner, other, artifact):
    url = f"/artifacts/{artifact}/content"
    assert client.get(url, headers=owner).content == b"Synthetic weekly report"
    assert client.get(url, headers=other).status_code == 404
    for actor, permitted in ((owner, True), (other, False)):
        items = rpc(client, actor, "artifact.list")["result"]["artifacts"]
        assert any(item["id"] == artifact for item in items) is permitted


def _demote(root, target):
    counts = asyncio.run(migration.demote(root, target))
    assert not database.postgres(target / "accounts.sqlite3")
    with pytest.raises(ValueError, match="(?i)active"):
        IdentityStore(root / "accounts.sqlite3")
    return counts


def test_private_jobs_preferences_and_artifacts_survive_both_cutovers(root, tmp_path):
    with TestClient(_app(root)[0]) as client:
        alice, admin = _login(client, "alice"), _login(client, "admin")
        old_login = alice
        legacy = rpc(
            client, alice, "task.create", title="local plan", conversation_id="plan"
        )["result"]["task"]["id"]
        for headers, text in ((alice, "member notes"), (admin, "admin notes")):
            assert "result" in rpc(
                client, headers, "writer.memory.set", revision=0, text=text
            )
        old_job = submit(client, admin, title="weekly")["id"]
        old_file = _approve(client, admin, old_job)
        pending = submit(client, alice, title="weekly")["id"]
        wait_status(client, alice, pending, "pending")
        _reject(client, admin, "job.get", job_id=pending)
        _private_artifact(client, admin, alice, old_file)

    counts = asyncio.run(migration.promote(root))
    assert counts["server_jobs"] == counts["writer_memory"] == 2
    assert database.postgres(root / "accounts.sqlite3")
    app, model = _app(root)
    with TestClient(app) as client:
        assert client.get("/auth/me", headers=old_login).status_code == 401
        alice, admin = _login(client, "alice"), _login(client, "admin")
        pg_login = alice
        _private_artifact(client, admin, alice, old_file)
        _reject(client, admin, "job.get", job_id=pending)
        assert "error" in decide(client, admin, pending, uuid4().hex)
        _reject(client, alice, "task.get", task_id=legacy)
        saved = rpc(client, alice, "writer.memory.get")["result"]
        assert saved == {"revision": 1, "text": "member notes"}
        new_file = _approve(client, alice, pending)
        _private_artifact(client, alice, admin, new_file)
        assert not model.requests

    target = tmp_path / "personal"
    assert _demote(root, target)["artifacts"] == 2
    with TestClient(_app(target)[0]) as client:
        assert client.get("/auth/me", headers=pg_login).status_code == 401
        alice, admin = _login(client, "alice"), _login(client, "admin")
        _private_artifact(client, alice, admin, new_file)
        _private_artifact(client, admin, alice, old_file)
        _reject(client, admin, "job.get", job_id=pending)
        assert rpc(client, alice, "writer.memory.get")["result"] == saved
        assert (
            rpc(client, admin, "writer.memory.get")["result"]["text"] == "admin notes"
        )
        plan = rpc(client, alice, "task.get", task_id=legacy)["result"]["task"]
        assert plan["title"] == "local plan"
        _reject(client, admin, "task.get", task_id=legacy)


def test_device_grants_cancel_retry_and_isolation_after_migration(root, tmp_path):
    with TestClient(_app(root)[0]) as client:
        former = _grant(client, _login(client, "alice"))
    assert asyncio.run(migration.promote(root))["grants"] == 1
    app, model = _app(root)
    with TestClient(app) as client:
        alice, admin = _login(client, "alice"), _login(client, "admin")
        _reject(client, alice, "device.poll", **former)
        migrated = rpc(client, alice, "device.list")["result"]["grants"]
        assert migrated[0]["state"] == "revoked"
        assert rpc(client, admin, "device.list")["result"]["grants"] == []

        auth = _grant(client, alice, mode="until")
        grant_id = auth["grant_id"]
        _reject(client, admin, "device.poll", **auth)
        _reject(client, admin, "device.revoke", grant_id=grant_id)
        _reject(
            client,
            admin,
            "job.submit",
            title="weekly",
            request_key=uuid4().hex,
            grant_id=grant_id,
        )
        for cancel in (True, False):
            params = dict(grant_id=grant_id, request_key=uuid4().hex)
            job = submit(client, alice, **params)["id"]
            assert submit(client, alice, **params)["id"] == job
            wait_status(client, alice, job, "waiting_device")
            request = rpc(client, alice, "device.poll", **auth)["result"]["request"]
            assert request["job_id"] == job
            claim = dict(**auth, request_id=request["request_id"], claim_id=uuid4().hex)
            _reject(client, admin, "device.claim", **claim)
            assert "result" in rpc(client, alice, "device.claim", **claim)
            reply = dict(**claim, version=_VERSION, text=_TEXT)
            if cancel:
                cancelled = rpc(client, alice, "job.cancel", job_id=job)["result"][
                    "job"
                ]
                assert cancelled["status"] == "cancelled"
                _reject(client, alice, "device.reply", **reply)
                assert not model.requests
            else:
                sent = rpc(client, alice, "device.reply", **reply)
                assert sent["result"]["grant"]["state"] == "delivered"
                assert rpc(client, alice, "device.reply", **reply) == sent
                artifact = _approve(client, alice, job)
                _private_artifact(client, alice, admin, artifact)
                assert len(model.requests) == 1 and _TEXT in str(model.requests[0])

    target = tmp_path / "returned"
    _demote(root, target)
    with TestClient(_app(target)[0]) as client:
        alice, admin = _login(client, "alice"), _login(client, "admin")
        _reject(client, alice, "device.poll", **auth)
        _private_artifact(client, alice, admin, artifact)
        records = rpc(client, alice, "device.history", grant_id=grant_id)["result"]
        assert len(records["requests"]) == 2
        _reject(client, admin, "device.history", grant_id=grant_id)


def test_database_outage_and_interrupted_rollback_keep_one_authority(
    root, tmp_path, monkeypatch
):
    from app.server.governed import postgres

    with TestClient(_app(root)[0]) as client:
        alice = _login(client, "alice")
        artifact = _approve(client, alice, submit(client, alice)["id"])
    asyncio.run(migration.promote(root))
    registry = root / "accounts.sqlite3"
    before = hashlib.sha256(registry.read_bytes()).digest()

    def unavailable(_url):
        raise ConnectionError("synthetic outage")

    with monkeypatch.context() as patch:
        patch.setattr(postgres, "_pool", unavailable)
        with pytest.raises(ConnectionError, match="synthetic outage"):
            IdentityStore(registry).create_user("offline", _PASSWORD)
    assert database.postgres(registry)
    assert hashlib.sha256(registry.read_bytes()).digest() == before

    interrupted = tmp_path / "interrupted"
    move_files = migration._move_files

    async def fail_after_copy(*args):
        await move_files(*args)
        raise OSError("interrupted migration")

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_move_files", fail_after_copy)
        with pytest.raises(OSError, match="interrupted migration"):
            asyncio.run(migration.demote(root, interrupted))
    assert not (interrupted / "accounts.sqlite3").exists()
    with TestClient(_app(root)[0]) as client:
        alice, admin = _login(client, "alice"), _login(client, "admin")
        _private_artifact(client, alice, admin, artifact)
    target = tmp_path / "retried"
    assert _demote(root, target)["artifacts"] == 1


def test_control_reconnects_only_while_its_generation_is_current(root):
    from app.server.governed import postgres

    asyncio.run(migration.promote(root))
    name = database.deployment(root)
    app, _ = _app(root)
    with TestClient(app) as client:
        # Make the next request, rather than a background poll, exercise recovery.
        client.portal.call(app.state.jobs.close)
        alice = _login(client, "alice")
        control = postgres._controls[name]
        original = control.db
        original.close()
        assert client.get("/health").status_code == 200
        assert client.get("/auth/me", headers=alice).status_code == 200
        assert not control.db.closed and control.db is not original
        with pytest.raises(ValueError, match="Another control host"):
            postgres._acquire(name)

        # Simulate a successor winning the race and advancing the generation
        # while the old host is disconnected. Retiring it must not revive us.
        with control.lock:
            control.db.close()
            with postgres._acquire(name) as replacement:
                replacement.execute(
                    "UPDATE " + name + ".deployment SET generation=generation+1"
                )
        assert client.get("/health").status_code == 503
        response = client.get("/auth/me", headers=alice)
        assert response.status_code == 503 and response.headers["retry-after"] == "3"
        with postgres._acquire(name):
            pass
    with TestClient(_app(root)[0]) as client:
        assert client.get("/health").status_code == 200


def test_health_reports_unreachable_postgres(root, monkeypatch):
    from app.server.governed import postgres

    asyncio.run(migration.promote(root))
    with TestClient(_app(root)[0]) as client:
        alice = _login(client, "alice")

        def offline(_):
            raise postgres.psycopg.OperationalError("private deployment details")

        with (
            client.websocket_connect("/rpc", headers=alice) as socket,
            monkeypatch.context() as patch,
        ):
            patch.setattr(postgres, "_pool", offline)
            socket.send_json({"jsonrpc": "2.0", "method": "job.list", "id": 1})
            with pytest.raises(WebSocketDisconnect) as disconnected:
                socket.receive_json()
            assert disconnected.value.code == 1013
            for path in ("/health", "/auth/me"):
                reply = client.get(path, headers=alice)
                assert reply.status_code == 503
                assert "private deployment" not in reply.text
                assert reply.headers["retry-after"] == "3"

            def timeout(_):
                raise TimeoutError

            patch.setattr(postgres, "_pool", timeout)
            failed = client.get("/health")
            assert failed.status_code == 503 and failed.headers["retry-after"] == "3"
        assert client.get("/auth/me", headers=alice).status_code == 200
