"""Cross-workspace dispatch and invalidation at inference/approval boundaries."""

import asyncio
import secrets
import time
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.server.governed.identity import IdentityStore
from app.server.governed.journal import digest
from tests.offline.server.test_governed_jobs import rpc, submit, wait_status
from tests.offline.server.test_governed_server import _PASSWORD, _app, _login


@pytest.fixture
def store(tmp_path):
    accounts = IdentityStore(tmp_path / "accounts.sqlite3")
    accounts.bootstrap("admin", _PASSWORD)
    return accounts


def test_fifth_workspace_can_receive_device_input_while_four_are_offline(
    tmp_path, store
):
    owners = [store.create_user(f"user{i}", _PASSWORD) for i in range(5)]
    # Put the replying device last in both creation and workspace order.
    owners.sort(key=lambda owner: owner.workspace_id)
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        waiting = []
        run_at = int(time.time())
        for owner in owners:
            headers = _login(client, owner.username)
            key = secrets.token_urlsafe(32)
            text = f"weekly notes from {owner.username}"
            grant = rpc(
                client,
                headers,
                "device.pair",
                device_name="laptop",
                label="notes",
                expires_at=run_at + 600,
                version=digest("v1"),
                sha256=digest(text),
                key_digest=digest(key),
            )["result"]["grant"]
            grant_id = grant["grant_id"]
            job_id = submit(client, headers, run_at=run_at, grant_id=grant_id)["id"]
            wait_status(client, headers, job_id, "waiting_device")
            waiting.append((headers, job_id))

        assert not model.requests
        auth = dict(grant_id=grant_id, key=key)
        request = rpc(client, headers, "device.poll", **auth)["result"]["request"]
        claim = dict(**auth, request_id=request["request_id"], claim_id=uuid4().hex)
        assert "result" in rpc(client, headers, "device.claim", **claim)
        assert "result" in rpc(
            client, headers, "device.reply", **claim, version=digest("v1"), text=text
        )
        wait_status(client, headers, job_id, "pending")
        assert len(model.requests) == 1
        assert text in str(model.requests[0])
        for other, item in waiting[:-1]:
            job = rpc(client, other, "job.get", job_id=item)["result"]["job"]
            assert job["status"] == "waiting_device"


def _publish_revision(client, admin):
    version = rpc(client, admin, "agent.draft", prompt="Write the revised report.")[
        "result"
    ]["version"]
    published = rpc(client, admin, "agent.publish", version=version)["result"]
    assert published["version"] == version


def _wait_for_transition(journal, owner, item, previous):
    # Read the journal without a client action, including after session revocation.
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        with journal._db() as db:
            job = db.execute(
                "SELECT * FROM server_jobs WHERE workspace_id=? AND id=?",
                (owner.workspace_id, item),
            ).fetchone()
        if job["status"] != previous:
            return job
        time.sleep(0.05)
    pytest.fail(f"job remained {previous}")


@pytest.mark.parametrize(
    "change, expected", [("disable", "cancelled"), ("publish", "expired")]
)
def test_inference_rechecks_owner_and_release_before_approval(
    tmp_path, store, monkeypatch, change, expected
):
    owner = store.create_user("alice", _PASSWORD)
    app, model = _app(tmp_path)
    started, resume = Event(), Event()
    complete = model.complete

    async def held_response(request):
        started.set()
        assert await asyncio.to_thread(resume.wait, 10)
        return await complete(request)

    monkeypatch.setattr(model, "complete", held_response)
    with TestClient(app) as client:
        admin, alice = _login(client, "admin"), _login(client, "alice")
        journal = app.state.jobs.db
        item = submit(client, alice)["id"]
        try:
            assert started.wait(8)
            assert journal.get(owner, item)["status"] == "running"
            if change == "disable":
                store.disable(owner.username)
            else:
                _publish_revision(client, admin)
        finally:
            resume.set()

        job = _wait_for_transition(journal, owner, item, "running")
        assert job["status"] == expected
        assert job["draft"] is None and job["artifact_id"] is None
        if change == "disable":
            from app.server.rpc import JsonRpcError

            with pytest.raises(JsonRpcError):
                journal.audit(owner, item)
        with journal._db() as db:
            events = db.execute(
                "SELECT status FROM job_events WHERE job_id=? ORDER BY seq", (item,)
            ).fetchall()
        assert [e["status"] for e in events] == ["queued", "running", expected]
        assert len(model.requests) == 1


def test_new_release_automatically_expires_pending_job_without_decision(
    tmp_path, store
):
    owner = store.create_user("alice", _PASSWORD)
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        admin, alice = _login(client, "admin"), _login(client, "alice")
        journal = app.state.jobs.db
        item = submit(client, alice)["id"]
        pending = wait_status(client, alice, item, "pending")
        assert pending["expires_at"] > time.time() + 60
        _publish_revision(client, admin)
        expired = _wait_for_transition(journal, owner, item, "pending")
        assert expired["status"] == "expired"
        assert expired["decided_by"] is None and expired["artifact_id"] is None
        events = journal.audit(owner, item)["events"]
        assert [e["status"] for e in events] == [
            "queued",
            "running",
            "pending",
            "expired",
        ]
        assert len(model.requests) == 1
