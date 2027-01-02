"""A device grant and its scheduled job commit or roll back together."""

import secrets
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.server.governed.identity import IdentityStore
from app.server.governed.journal import digest
from tests.offline.server.test_governed_jobs import rpc, submit, wait_status
from tests.offline.server.test_governed_server import _PASSWORD, _app, _login


@pytest.fixture
def member(tmp_path):
    accounts = IdentityStore(tmp_path / "accounts.sqlite3")
    accounts.bootstrap("admin", _PASSWORD)
    return accounts.create_user("alice", _PASSWORD)


def _pair(client, headers):
    key = secrets.token_urlsafe(32)
    grant = rpc(
        client,
        headers,
        "device.pair",
        device_name="laptop",
        label="weekly",
        expires_at=int(time.time()) + 600,
        version=digest("version"),
        sha256=digest("input"),
        key_digest=digest(key),
    )["result"]["grant"]
    return grant, dict(grant_id=grant["grant_id"], key=key)


def test_impossible_schedule_rejected_before_consuming_grant_or_request_key(
    tmp_path, member
):
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        headers = _login(client, member.username)
        grant, auth = _pair(client, headers)
        params = dict(
            title="report", request_key=uuid4().hex, grant_id=auth["grant_id"]
        )
        for invalid in (grant["expires_at"], grant["expires_at"] + 60):
            assert "error" in rpc(
                client, headers, "job.submit", run_at=invalid, **params
            )
        assert rpc(client, headers, "job.list")["result"]["jobs"] == []
        assert rpc(client, headers, "device.list")["result"]["grants"] == [grant]

        params["run_at"] = grant["expires_at"] - 120
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, retry = pool.map(
                lambda _: submit(client, headers, **params), range(2)
            )
        assert first == retry and first["status"] == "queued"
        params["request_key"] = uuid4().hex
        assert "error" in rpc(client, headers, "job.submit", **params)
        assert len(rpc(client, headers, "job.list")["result"]["jobs"]) == 1
        assert rpc(client, headers, "device.poll", **auth)["result"]["request"] is None
        assert not model.requests


def test_job_and_grant_rollback_on_failed_submit_and_cancel_then_restart(
    tmp_path, member
):
    app, model = _app(tmp_path)
    with TestClient(app) as client:
        headers = _login(client, member.username)
        grant, auth = _pair(client, headers)
        params = dict(
            title="report", request_key=uuid4().hex, grant_id=grant["grant_id"]
        )

        # Interrupt after the grant update and before the account transaction commits.
        with closing(sqlite3.connect(tmp_path / "accounts.sqlite3")) as db:
            db.execute("""
                CREATE TRIGGER interrupt_submit BEFORE INSERT ON job_requests
                BEGIN SELECT RAISE(ABORT, 'interrupted submit'); END
            """)
            assert "error" in rpc(client, headers, "job.submit", **params)
            assert rpc(client, headers, "device.list")["result"]["grants"] == [grant]
            assert rpc(client, headers, "job.list")["result"]["jobs"] == []
            db.execute("DROP TRIGGER interrupt_submit")

            item = submit(client, headers, **params)["id"]
            wait_status(client, headers, item, "waiting_device")
            request = rpc(client, headers, "device.poll", **auth)["result"]["request"]
            assert request["job_id"] == item
            claim = dict(**auth, request_id=request["request_id"], claim_id=uuid4().hex)
            assert "result" in rpc(client, headers, "device.claim", **claim)

            db.execute("""
                CREATE TRIGGER interrupt_cancel BEFORE INSERT ON job_events
                WHEN NEW.status='cancelled'
                BEGIN SELECT RAISE(ABORT, 'interrupted cancel'); END
            """)
            assert "error" in rpc(client, headers, "job.cancel", job_id=item)
            assert (
                rpc(client, headers, "device.poll", **auth)["result"]["request"]
                == request
            )
            assert app.state.jobs.db.get(member, item)["status"] == "waiting_device"
            db.execute("DROP TRIGGER interrupt_cancel")

        assert (
            rpc(client, headers, "job.cancel", job_id=item)["result"]["job"]["status"]
            == "cancelled"
        )
        assert not model.requests

    restarted, model = _app(tmp_path)
    with TestClient(restarted) as client:
        headers = _login(client, member.username)
        retry = submit(client, headers, **params)
        assert retry["id"] == item and retry["status"] == "cancelled"
        assert rpc(client, headers, "device.poll", **auth)["result"] == {
            "state": "revoked",
            "request": None,
        }
        assert "error" in rpc(client, headers, "device.claim", **claim)
        assert "error" in rpc(
            client,
            headers,
            "device.reply",
            **claim,
            version=digest("version"),
            text="input",
        )
        assert rpc(client, headers, "job.cancel", job_id=item)["result"]["job"] == retry
        audit = rpc(client, headers, "job.audit", job_id=item)["result"]
        assert [event["status"] for event in audit["events"]] == [
            "queued",
            "waiting_device",
            "cancelled",
        ]
        assert not model.requests
