"""Acceptance path: private input, durable scheduling, decision and receipt."""

import secrets
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.server.governed.app import create_server
from app.server.governed.identity import IdentityStore
from app.server.governed.journal import digest
from tests.offline.server.test_governed_server import _PASSWORD, _app, _call, _login


@pytest.fixture
def accounts(tmp_path):
    store = IdentityStore(tmp_path / "accounts.sqlite3")
    store.bootstrap("admin", _PASSWORD)
    store.create_user("alice", _PASSWORD)
    return store


def rpc(client, headers, method, **params):
    reply = client.post(
        "/rpc",
        headers=headers,
        json={
            "id": 1,
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        },
    )
    assert reply.status_code == 200
    return reply.json()


def submit(client, headers, **options):
    options.setdefault("title", "weekly")
    options.setdefault("request_key", uuid4().hex)
    return rpc(client, headers, "job.submit", **options)["result"]["job"]


def wait_status(client, headers, item, status):
    for _ in range(180):
        job = rpc(client, headers, "job.get", job_id=item)["result"]["job"]
        if job["status"] == status:
            return job
        time.sleep(0.05)
    pytest.fail(f"expected {status}, got {job['status']}")


def decide(client, headers, job, key, decision="approve"):
    return rpc(
        client, headers, "job.decide", job_id=job, decision=decision, request_key=key
    )


def test_offline_schedule_restart_concurrent_decisions_and_ownership(
    tmp_path, accounts
):
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        a, b = _login(client, "alice"), _login(client, "admin")
        params = dict(
            filename="same.csv",
            content="private-text",
            run_at=int(time.time()) + 2,
            request_key="submit-1",
        )
        item = submit(client, a, **params)["id"]
        assert submit(client, a, **params)["id"] == item
        assert "error" in rpc(client, a, "job.submit", title="changed", **params)
        other = submit(
            client,
            b,
            **{**params, "content": "other-text", "run_at": int(time.time()) + 600},
        )
        assert other["id"] != item
        assert [j["id"] for j in rpc(client, b, "job.list")["result"]["jobs"]] == [
            other["id"]
        ]
        for method in ("job.get", "job.audit", "job.cancel"):
            assert "error" in rpc(client, b, method, job_id=item)
        assert client.post("/auth/logout", headers=a).status_code == 204
        assert client.post("/auth/logout", headers=b).status_code == 204
        # No connected client or valid login while inference runs.
        for _ in range(140):
            if model.requests:
                break
            time.sleep(0.05)
        assert len(model.requests) == 1
        assert "private-text" in str(model.requests)
        assert "other-text" not in str(model.requests)
    app, second = _app(tmp_path)
    with TestClient(app) as client:
        a, b = _login(client, "alice"), _login(client, "admin")
        assert (
            wait_status(client, a, item, "pending")["draft"]
            == "Synthetic weekly report"
        )
        assert "error" in decide(client, b, item, "wrong-user")
        assert not rpc(client, a, "artifact.list")["result"]["artifacts"]
        keys = ["first-key", "second-key", "first-key"]
        with ThreadPoolExecutor(max_workers=3) as pool:
            replies = list(pool.map(lambda k: decide(client, a, item, k), keys))
        receipts = [r["result"]["job"]["artifact_id"] for r in replies]
        assert len(set(receipts)) == 1 and receipts[0]
        assert "error" in decide(client, a, item, "first-key", "deny")
        assert "error" in decide(client, a, item, "different-key", "deny")
        assert len(rpc(client, a, "artifact.list")["result"]["artifacts"]) == 1
        path = f"/artifacts/{receipts[0]}/content"
        assert client.get(path, headers=b).status_code == 404
        assert client.get(path, headers=a).content == b"Synthetic weekly report"
        with client.websocket_connect("/rpc", headers=a) as ws:
            audit = _call(ws, "job.audit", job_id=item)[0]["result"]
        assert audit["user_id"] == audit["decided_by"]
        assert audit["input_digest"] == digest("private-text")
        assert [e["status"] for e in audit["events"]] == [
            "queued",
            "running",
            "pending",
            "publishing",
            "completed",
        ]
        assert not second.requests


@pytest.mark.parametrize(
    "scenario", ["expired", "denied", "revoked", "changed", "corrupt"]
)
def test_invalid_decision_never_publishes(tmp_path, accounts, scenario):
    app, _ = _app(tmp_path)
    with TestClient(app) as client:
        a = _login(client, "alice")
        item = submit(client, a)["id"]
        wait_status(client, a, item, "pending")
        if scenario == "expired":
            with sqlite3.connect(tmp_path / "accounts.sqlite3") as db:
                db.execute("UPDATE server_jobs SET expires_at=0")
        if scenario == "revoked":
            accounts.disable("alice")
            assert client.post("/rpc", headers=a, json={}).status_code == 401
            return
        if scenario == "changed":
            app.state.jobs.agent.version = "changed"
        if scenario == "corrupt":
            with sqlite3.connect(tmp_path / "accounts.sqlite3") as db:
                db.execute("UPDATE server_jobs SET draft='unreviewed version'")
        decide(
            client,
            a,
            item,
            "decision-key",
            "deny" if scenario == "denied" else "approve",
        )
        assert not rpc(client, a, "artifact.list")["result"]["artifacts"]
        assert rpc(client, a, "job.get", job_id=item)["result"]["job"]["status"] in (
            "review",
            "expired",
            "denied",
        )


def test_device_wait_does_not_delay_server_input_or_a_second_grant(tmp_path, accounts):
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        a, b = _login(client, "alice"), _login(client, "admin")

        def pair():
            key = secrets.token_urlsafe(32)
            grant = rpc(
                client,
                a,
                "device.pair",
                device_name="laptop",
                label="weekly",
                expires_at=int(time.time()) + 600,
                version=digest("v1"),
                sha256=digest("device copy"),
                key_digest=digest(key),
            )
            return dict(key=key, grant_id=grant["result"]["grant"]["grant_id"])

        offline = pair()
        online = pair()
        waiting = submit(client, a, grant_id=offline["grant_id"])["id"]
        wait_status(client, a, waiting, "waiting_device")
        assert "error" in rpc(
            client,
            b,
            "job.submit",
            title="weekly",
            request_key=uuid4().hex,
            grant_id=offline["grant_id"],
        )
        next_job = submit(client, a, grant_id=online["grant_id"])["id"]
        local = submit(client, a, content="server copy", filename="same.csv")["id"]
        wait_status(client, a, local, "pending")
        wait_status(client, a, next_job, "waiting_device")
        request = rpc(client, a, "device.poll", **online)["result"]["request"]
        claim = dict(**online, request_id=request["request_id"], claim_id=uuid4().hex)
        assert "result" in rpc(client, a, "device.claim", **claim)
        assert "result" in rpc(
            client, a, "device.reply", **claim, version=digest("v1"), text="device copy"
        )
        wait_status(client, a, next_job, "pending")
        assert len(model.requests) == 2
        assert (
            rpc(client, a, "job.cancel", job_id=waiting)["result"]["job"]["status"]
            == "cancelled"
        )
        assert rpc(client, a, "device.poll", **offline)["result"]["request"] is None


def test_recovery_reuses_committed_receipt_without_republishing(tmp_path, accounts):
    app, _ = _app(tmp_path)
    with TestClient(app) as client:
        a = _login(client, "alice")
        item = submit(client, a)["id"]
        wait_status(client, a, item, "pending")
        receipt = decide(client, a, item, "publish-key")["result"]["job"]["artifact_id"]
    # Recreate an interrupted acknowledgement after the artifact commit.
    with sqlite3.connect(tmp_path / "accounts.sqlite3") as db:
        db.execute("UPDATE server_jobs SET status='publishing',artifact_id=NULL")
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        a = _login(client, "alice")
        assert wait_status(client, a, item, "completed")["artifact_id"] == receipt
        assert rpc(client, a, "artifact.list")["result"]["count"] == 1
        assert not model.requests


def test_release_is_admin_only_immutable_and_retained_across_restart(
    tmp_path, accounts
):
    app, _ = _app(tmp_path)
    with TestClient(app) as client:
        admin, alice = _login(client, "admin"), _login(client, "alice")
        item = submit(client, alice)["id"]
        wait_status(client, alice, item, "pending")
        old = rpc(client, alice, "agent.list")["result"]["agents"][0]["version"]
        assert "error" in rpc(client, alice, "agent.draft", prompt="new")
        assert "error" in rpc(client, alice, "agent.revisions")
        draft = rpc(client, admin, "agent.draft", prompt="Summarize this task.")[
            "result"
        ]
        assert rpc(client, alice, "agent.list")["result"]["agents"][0]["version"] == old
        version = draft["version"]
        assert "error" in rpc(client, alice, "agent.publish", version=version)
        assert "result" in rpc(client, admin, "agent.publish", version=version)
        assert "error" in rpc(client, admin, "agent.publish", version=old)
        assert (
            rpc(client, alice, "agent.list")["result"]["agents"][0]["version"]
            == version
        )
        assert (
            decide(client, alice, item, "new-version")["result"]["job"]["status"]
            == "expired"
        )
        assert rpc(client, alice, "artifact.list")["result"]["count"] == 0
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        alice, admin = _login(client, "alice"), _login(client, "admin")
        job = submit(client, alice)
        assert job["version"] == version
        wait_status(client, alice, job["id"], "pending")
        assert "Summarize this task." in str(model.requests[0])
        assert "error" in rpc(client, alice, "agent.disable", version=version)
        assert "result" in rpc(client, admin, "agent.disable", version=version)
        assert rpc(client, alice, "agent.list")["result"]["agents"] == []
        assert "error" in rpc(
            client, alice, "job.submit", title="test", request_key="disabled"
        )
        assert (
            decide(client, alice, job["id"], "no-release")["result"]["job"]["status"]
            == "expired"
        )
    with TestClient(_app(tmp_path)[0]) as client:
        assert (
            rpc(client, _login(client, "alice"), "agent.list")["result"]["agents"] == []
        )


@pytest.mark.parametrize("missing", [True, False])
def test_unavailable_profile_preserves_queued_and_pending_jobs(
    tmp_path, accounts, missing, monkeypatch
):
    app, first = _app(tmp_path)
    with TestClient(app) as client:
        alice = _login(client, "alice")
        pending = submit(client, alice)["id"]
        wait_status(client, alice, pending, "pending")
        future = submit(client, alice, run_at=int(time.time()) + 600)["id"]

    if missing:
        paused = create_server(tmp_path)
    else:
        with monkeypatch.context() as env:
            env.setenv("OPENAI_MODEL", "different-offline-model")
            paused, other = _app(tmp_path)
    with TestClient(paused) as client:
        alice = _login(client, "alice")
        assert rpc(client, alice, "agent.list")["result"]["agents"] == []
        assert "error" in decide(client, alice, pending, "approve-later")
        assert "error" in rpc(
            client, alice, "job.submit", title="new", request_key=uuid4().hex
        )
        assert paused.state.jobs.agent.profile_unavailable
        wait_status(client, alice, future, "queued")
        wait_status(client, alice, pending, "pending")
        if not missing:
            assert not other.requests

    app, second = _app(tmp_path)
    with TestClient(app) as client:
        alice = _login(client, "alice")
        receipt = decide(client, alice, pending, "approve-later")
        assert receipt["result"]["job"]["artifact_id"]
        wait_status(client, alice, future, "queued")
        assert len(first.requests) == 1
        assert not second.requests
