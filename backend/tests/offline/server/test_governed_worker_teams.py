"""Exercise the real HTTP pull queue with synthetic team users and no model calls."""

import pytest
from fastapi.testclient import TestClient

from app.server.governed import identity, teams
from app.server.governed.identity import IdentityStore
from tests.offline.server.test_governed_jobs import rpc, submit, wait_status
from tests.offline.server.test_governed_server import _PASSWORD, _app, _login


class _Queue:
    def __init__(self, client, cluster):
        self.client = client
        self.worker = {"Authorization": "Worker " + cluster.enroll("a", 1)}
        self.contract = {"profile": cluster.profile, "protocol": 1, "version": "1"}
        self.admin = _login(client, "root")
        owner = _login(client, "owner")
        team = rpc(client, owner, "team.create", name="project")["result"]["team"]
        self.scope = {"X-TaskMind-Workspace": team["workspace_id"]}
        self.owner = owner | self.scope
        self.runner = self.admin | self.scope
        self.assign("root", "runner")

    def assign(self, username, role):
        if role:
            result = rpc(
                self.client, self.owner, "team.set_member", username=username, role=role
            )
        else:
            result = rpc(self.client, self.owner, "team.remove", username=username)
        assert result["result"]["ok"]

    def enqueue(self, headers=None):
        job = submit(self.client, headers or self.runner, title="synthetic authoring")[
            "id"
        ]
        wait_status(self.client, self.owner, job, "ready")
        return job

    def call(self, method, expected=200, **params):
        response = self.client.post(
            "/worker/" + method, json=params, headers=self.worker
        )
        assert response.status_code == expected, response.text
        return response.json()

    def claim(self, item):
        lease = self.call("claim", **self.contract)["lease"]
        assert lease["job_id"] == item
        return lease

    def status(self, job):
        return rpc(self.client, self.owner, "job.get", job_id=job)["result"]["job"]


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setattr(identity, "_ROUNDS", 1)
    store = IdentityStore(tmp_path / "accounts.sqlite3")
    store.bootstrap("root", _PASSWORD)
    store.create_user("owner", _PASSWORD)
    app, model = _app(tmp_path)
    cluster = app.state.jobs.cluster
    cluster.external = True
    with TestClient(app) as client:
        yield _Queue(client, cluster)
    assert not model.requests


@pytest.mark.parametrize("checkpoint", [False, True])
def test_worker_cannot_commit_after_membership_revocation_and_rejoin(queue, checkpoint):
    item = queue.enqueue()
    lease = queue.claim(item)
    assert "synthetic authoring" in queue.call("start", **lease)["prompt"]
    if checkpoint:
        assert queue.call("checkpoint", **lease, draft="draft", tokens=31)["ok"]
    queue.assign("root", None)
    queue.assign("root", "runner")
    if checkpoint:
        assert queue.call("finish", **lease)["cancelled"]
    else:
        assert queue.call("checkpoint", **lease, draft="draft", tokens=31)["cancelled"]
    queue.call("finish", expected=409, **lease)
    job = queue.status(item)
    assert job["status"] == "cancelled"
    assert not job["draft"] and not job["artifact_id"]
    assert queue.call("claim", **queue.contract)["lease"] is None
    assert rpc(queue.client, queue.owner, "team.audit")["result"]["used"] == 1


def test_expired_service_does_not_send_private_input_to_worker(queue, monkeypatch):
    service = rpc(
        queue.client, queue.owner, "team.service_create", name="nightly", ttl_seconds=60
    )["result"]
    auth = {"Authorization": "Bearer " + service["token"]}
    item = queue.enqueue(auth)
    lease = queue.claim(item)
    monkeypatch.setattr(teams, "time", lambda: service["expires_at"])
    reply = queue.call("start", **lease)
    assert reply.get("cancelled") and "prompt" not in reply
    assert queue.status(item)["status"] == "cancelled"
    assert queue.client.get("/auth/me", headers=auth).status_code == 401
    queue.call("renew", expected=409, **lease)


def test_cancellation_removes_waiting_and_leased_work(queue):
    for leased in (False, True):
        item = queue.enqueue()
        if leased:
            lease = queue.claim(item)
            assert queue.call("start", **lease)["prompt"]
        result = rpc(queue.client, queue.runner, "job.cancel", job_id=item)
        assert result["result"]["job"]["status"] == "cancelled"
        if leased:
            queue.call("checkpoint", expected=409, **lease, draft="stale", tokens=2)
            queue.call("finish", expected=409, **lease)
        assert queue.call("claim", **queue.contract)["lease"] is None
        assert queue.status(item)["draft"] is None
    assert rpc(queue.client, queue.owner, "team.audit")["result"]["used"] == 2


def test_team_scopes_cannot_control_cluster_and_worker_cannot_bypass_role(queue):
    for user in (queue.owner, queue.runner):
        assert "error" in rpc(queue.client, user, "cluster.status")
        assert "error" in rpc(queue.client, user, "cluster.disable", worker_id="a")
        assert (
            queue.client.post(
                "/worker/claim", headers=user, json=queue.contract
            ).status_code
            == 401
        )
    assert queue.client.get("/auth/me", headers=queue.worker).status_code == 401
    assert rpc(queue.client, queue.admin, "cluster.status")["result"]["external"]
    item = queue.enqueue()
    assert rpc(queue.client, queue.admin, "cluster.drain", worker_id="a")["result"][
        "ok"
    ]
    assert queue.call("claim", **queue.contract)["lease"] is None
    assert rpc(queue.client, queue.admin, "cluster.resume", worker_id="a")["result"][
        "ok"
    ]
    lease = queue.claim(item)
    assert queue.call("start", **lease)["prompt"]
    assert queue.call("checkpoint", **lease, draft="manual review", tokens=42)["ok"]
    assert queue.call("finish", **lease)["ok"]
    assert queue.status(item)["status"] == "pending"
    assert queue.status(item)["draft"] == "manual review"
    assert "error" in rpc(
        queue.client,
        queue.runner,
        "job.decide",
        job_id=item,
        request_key="worker-decision",
        decision="approve",
    )
    usage = rpc(queue.client, queue.owner, "team.audit")["result"]["usage"]
    assert usage[0]["tokens"] == 42 and usage[0]["jobs"] == 1
    assert rpc(queue.client, queue.admin, "cluster.disable", worker_id="a")["result"][
        "ok"
    ]
    queue.call("claim", expected=401, **queue.contract)
