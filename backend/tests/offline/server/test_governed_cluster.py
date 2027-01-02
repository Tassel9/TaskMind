"""Exercise the real control API without sending a request to a model provider."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.server.governed.identity import IdentityStore
from tests.offline.server.test_governed_jobs import decide, rpc, submit, wait_status
from tests.offline.server.test_governed_server import _PASSWORD, _app, _login


@pytest.fixture
def root(tmp_path):
    users = IdentityStore(tmp_path / "accounts.sqlite3")
    users.bootstrap("admin", _PASSWORD)
    users.create_user("alice", _PASSWORD)
    return tmp_path


def controller(root):
    app, _ = _app(root)
    app.state.jobs.cluster.external = True
    return app


def send(client, token, method, payload, expected=200):
    r = client.post(
        "/worker/" + method, json=payload, headers={"Authorization": "Worker " + token}
    )
    assert r.status_code == expected, r.text
    return r.json()


def contract(cluster):
    return {"profile": cluster.profile, "protocol": 1, "version": "1.0"}


def expire(cluster):
    with cluster.db._db(write=True) as db:
        db.execute("UPDATE worker_leases SET expires=0")


@pytest.mark.parametrize("interrupted", ["claim", "start", "checkpoint"])
def test_restart_takeover_and_fencing(root, interrupted):
    app = controller(root)
    cluster = app.state.jobs.cluster
    a, b = cluster.enroll("node-a", 1), cluster.enroll("node-b", 1)
    with TestClient(app) as client:
        user = _login(client, "alice")
        job = submit(client, user, title="demo")["id"]
        wait_status(client, user, job, "ready")
        lease = send(client, a, "claim", contract(cluster))["lease"]
        assert lease["job_id"] == job
        send(client, b, "start", lease, 409)
        assert send(client, a, "renew", lease)["ok"]
        if interrupted != "claim":
            assert "demo" in send(client, a, "start", lease)["prompt"]
            send(client, a, "start", lease, 409)
        checkpoint = dict(lease, draft="first draft", tokens=41)
        if interrupted == "checkpoint":
            assert send(client, a, "checkpoint", checkpoint)["ok"]
            assert send(client, a, "checkpoint", checkpoint)["ok"]
            send(client, a, "checkpoint", dict(checkpoint, draft="different"), 409)

    app = controller(root)
    with TestClient(app) as client:
        user = _login(client, "alice")
        assert send(client, b, "claim", contract(cluster))["lease"] is None
        expire(cluster)
        send(client, a, "renew", lease, 409)
        if interrupted == "start":
            wait_status(client, user, job, "review")
            assert send(client, b, "claim", contract(cluster))["lease"] is None
            send(client, a, "checkpoint", checkpoint, 409)
            return
        wait_status(client, user, job, "ready")
        fresh = send(client, b, "claim", contract(cluster))["lease"]
        assert fresh["job_id"] == job and fresh["fence"] != lease["fence"]
        send(client, a, "finish", lease, 409)
        send(client, a, "checkpoint", checkpoint, 409)
        data = send(client, b, "start", fresh)
        if interrupted == "checkpoint":
            assert data == {"checkpoint": True}
        else:
            assert data["prompt"].startswith("demo")
            send(client, b, "checkpoint", dict(fresh, draft="first draft", tokens=41))
        assert send(client, b, "finish", fresh)["ok"]
        assert wait_status(client, user, job, "pending")["tokens"] == 41
        ids = [
            decide(client, user, job, key)["result"]["job"]["artifact_id"]
            for key in ("retry-key-1", "retry-key-2")
        ]
        assert ids[0] == ids[1]
        assert (
            client.get("/artifacts/" + ids[0] + "/content", headers=user).content
            == b"first draft"
        )
        send(client, b, "finish", fresh, 409)
        with cluster.db._db() as db:
            assert db.execute("SELECT count(*) FROM worker_results").fetchone()[0] == 0


def test_competing_workers_drain_resume_disable_and_event_catchup(root):
    app = controller(root)
    cluster = app.state.jobs.cluster
    workers = [cluster.enroll("w" + str(i), 1) for i in range(2)]
    with TestClient(app) as client:
        root_user = _login(client, "admin")
        user = _login(client, "alice")
        job = submit(client, user)["id"]
        wait_status(client, user, job, "ready")
        info = contract(cluster)
        for key, value in (
            ("version", 4),
            ("protocol", True),
            ("profile", "different"),
        ):
            send(client, workers[0], "claim", {**info, key: value}, 409)
        send(client, "x" * 43, "claim", info, 401)
        with ThreadPoolExecutor(2) as pool:
            replies = list(
                pool.map(lambda t: send(client, t, "claim", info)["lease"], workers)
            )
        assert replies.count(None) == 1
        i = 1 - replies.index(None)
        lease = replies[i]
        assert lease["job_id"] == job
        args = {"worker_id": "w" + str(i)}
        assert "error" in rpc(client, user, "cluster.drain", **args)
        assert "result" in rpc(client, root_user, "cluster.drain", **args)
        assert send(client, workers[i], "claim", info)["state"] == "draining"
        assert send(client, workers[i], "renew", lease)["ok"]
        assert "result" in rpc(client, root_user, "cluster.resume", **args)
        assert "result" in rpc(client, root_user, "cluster.disable", **args)
        send(client, workers[i], "start", lease, 401)
        wait_status(client, user, job, "ready")
        assert not rpc(client, root_user, "job.events")["result"]["events"]
        cursor = 0
        events = []
        for _ in range(10):
            page = rpc(client, user, "job.events", after=cursor, limit=1)["result"]
            events.extend(page["events"])
            cursor = page["cursor"]
            if not page["more"]:
                break
        assert [e["status"] for e in events] == ["queued", "ready", "running", "ready"]
        assert not rpc(client, user, "job.events", after=cursor)["result"]["events"]
        assert "error" in rpc(client, user, "job.events", limit=201)


def test_queue_unavailable_recovers_without_double_claim(root, monkeypatch):
    app = controller(root)
    jobs = app.state.jobs
    with TestClient(app) as client:
        user = _login(client, "alice")
        original = jobs.db.due
        failures = []

        def fail(version):
            failures.append(time.time())
            raise OSError

        monkeypatch.setattr(jobs.db, "due", fail)
        key = dict(request_key="outage-request")
        job = submit(client, user, **key)["id"]
        for _ in range(80):
            if failures:
                break
            time.sleep(0.03)
        assert failures
        monkeypatch.setattr(jobs.db, "due", original)
        wait_status(client, user, job, "ready")
        assert submit(client, user, **key)["id"] == job
        assert len(rpc(client, user, "job.list")["result"]["jobs"]) == 1
