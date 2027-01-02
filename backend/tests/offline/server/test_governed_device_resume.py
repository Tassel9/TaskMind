"""Offline device exercise with real RPC, private grants and temporary local files."""

import hashlib
import os
import sqlite3
from argparse import Namespace
from contextlib import closing
from time import time
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.server.governed import device, device_local, devices
from app.server.governed.identity import IdentityStore
from tests.offline.server.test_governed_jobs import decide, rpc, submit, wait_status
from tests.offline.server.test_governed_server import _PASSWORD, _app, _login


@pytest.fixture
def server(tmp_path, monkeypatch):
    root = tmp_path / "server"
    store = IdentityStore(root / "accounts.sqlite3")
    store.bootstrap("admin", _PASSWORD)
    store.create_user("alice", _PASSWORD)
    app, model = _app(root)
    monkeypatch.setattr(device, "sleep", lambda _: None)
    monkeypatch.setattr("builtins.input", lambda _: "YES")
    with TestClient(app) as client:
        admin = _login(client, "admin")
        alice = _login(client, "alice")
        client.headers.update(alice)
        yield client, alice, admin, model


def _args(tmp_path, command="allow", **options):
    return Namespace(
        command=command,
        file=tmp_path / "private.txt",
        name="test computer",
        label="weekly",
        username="alice",
        url="http://127.0.0.1:8765",
        ttl=600,
        state=tmp_path / "pairing",
        ask=True,
        **options,
    )


def _request(client, headers):
    paired = rpc(client, headers, "device.list")["result"]["grants"][0]
    job = submit(client, headers, grant_id=paired["grant_id"])
    wait_status(client, headers, job["id"], "waiting_device")
    return job["id"]


def test_resume_original_binding_after_interrupted_claim_without_repair(
    tmp_path, server
):
    client, alice, _, model = server
    args = _args(tmp_path)
    args.file.write_text("approved version", encoding="utf8")
    claims = []
    jobs = []

    def call(method, params):
        assert args.file.name not in str(params)
        result = device._rpc(client, method, params)
        if method == "pair":
            jobs.append(_request(client, alice))
        if method == "claim":
            claims.append(params)
            if len(claims) == 1:
                raise KeyboardInterrupt
        return result

    with pytest.raises(KeyboardInterrupt):
        device._serve(args, call)
    assert len(claims) == 1
    saved = device_local.restore(args.state)
    assert saved["key"] == claims[0]["key"]
    assert "approved version" not in str(saved)
    assert alice["Authorization"].split()[1] not in str(saved)
    assert str(args.file) not in str(saved)

    resume = _args(tmp_path, "resume")
    resume.username = "admin"
    with pytest.raises(ValueError):
        device._serve(resume, call)
    resume.username = "alice"
    resume.file = tmp_path / "other.txt"
    with pytest.raises(ValueError):
        device._serve(resume, call)

    assert device._serve(_args(tmp_path, "resume"), call) == 0
    assert len(jobs) == 1 and all(claim == claims[0] for claim in claims)
    wait_status(client, alice, jobs[0], "pending")
    assert len(model.requests) == 1
    assert "approved version" in str(model.requests[0])


def test_read_permission_does_not_grant_upload(tmp_path, server, monkeypatch):
    client, alice, _, model = server
    args = _args(tmp_path)
    args.file.write_text("not for transfer", encoding="utf8")
    answers = iter(["YES", "YES", "NO"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    jobs = []

    def call(method, params):
        assert "not for transfer" not in str(params)
        result = device._rpc(client, method, params)
        if method == "pair":
            jobs.append(_request(client, alice))
        if method == "reply":
            assert params["deny"] == "declined" and "text" not in params
        return result

    assert device._serve(args, call) == 1
    wait_status(client, alice, jobs[0], "failed")
    assert not model.requests


@pytest.mark.parametrize("end", ["changed", "revoked"])
def test_timed_grant_distinct_jobs_retry_then_invalidation(tmp_path, server, end):
    client, alice, _, model = server
    args = _args(tmp_path, until=True)
    args.file.write_text("approved", encoding="utf8")
    jobs, receipts, grants = [], [], []

    def next_job():
        job = _request(client, alice)
        jobs.append(job)
        assert "error" in rpc(
            client,
            alice,
            "job.submit",
            title="duplicate",
            request_key=uuid4().hex,
            grant_id=grants[0],
        )

    def call(method, params):
        assert len(jobs) <= 3
        if method == "claim" and len(jobs) == 3 and end == "revoked":
            device._rpc(client, "revoke", {"grant_id": grants[0]})
        result = device._rpc(client, method, params)
        if method == "pair":
            grant = result["grant"]
            grants.append(grant["grant_id"])
            assert grant["operation"] == "read" and grant["mode"] == "until"
            next_job()
        if method == "reply":
            assert device._rpc(client, method, params) == result
            if len(jobs) < 3:
                wait_status(client, alice, jobs[-1], "pending")
                receipts.append(result["grant"]["receipt"]["request_id"])
                next_job()
                if len(jobs) == 3 and end == "changed":
                    args.file.write_text("new private version", encoding="utf8")
            else:
                assert "text" not in params and params["deny"] == "changed"
        return result

    if end == "changed":
        assert device._serve(args, call) == 1
    else:
        with pytest.raises(ValueError, match="unconfirmed"):
            device._serve(args, call)
    wait_status(client, alice, jobs[-1], "failed")
    assert len(set(receipts)) == 2 and len(model.requests) == 2
    assert "new private version" not in str(model.requests)
    records = device._rpc(client, "history", {"grant_id": grants[0]})["requests"]
    assert {g["job_id"] for g in records} == set(jobs)
    assert "approved" not in str(records)


def _artifact(client, headers):
    item = submit(client, headers)["id"]
    wait_status(client, headers, item, "pending")
    return decide(client, headers, item, uuid4().hex)["result"]["job"]["artifact_id"]


@pytest.mark.parametrize("loss", ["before", "after"])
def test_exclusive_save_recovers_a_lost_receipt_without_rewriting(
    tmp_path, server, loss
):
    client, alice, admin, _ = server
    artifact = _artifact(client, alice)
    args = _args(tmp_path, "save")
    downloads, replies = [], []

    def download(item):
        downloads.append(item)
        return device._download(client, item)

    def call(method, params):
        assert args.file.name not in str(params)
        if method == "saved":
            replies.append(params)
            if loss == "before" and len(replies) == 1:
                raise KeyboardInterrupt
        result = device._rpc(client, method, params)
        if method == "pair":
            grant = result["grant"]
            assert grant["operation"] == "save"
            assignment = dict(grant_id=grant["grant_id"], artifact_id=artifact)
            assert "error" in rpc(client, admin, "device.save", **assignment)
            assert "error" in rpc(
                client, alice, "device.save", **assignment, path="foo"
            )
            assert "error" in rpc(
                client,
                alice,
                "job.submit",
                title="read",
                request_key=uuid4().hex,
                grant_id=grant["grant_id"],
            )
            first = device._rpc(client, "save", assignment)
            assert first == device._rpc(client, "save", assignment)
        if method == "saved" and loss == "after" and len(replies) == 1:
            raise httpx.ReadError("lost receipt")
        return result

    if loss == "before":
        with pytest.raises(KeyboardInterrupt):
            device._serve(args, call, download)
        args = _args(tmp_path, "resume")
    assert device._serve(args, call, download) == 0
    assert downloads == [artifact] and len(replies) == 2 and replies[0] == replies[1]
    assert args.file.read_text(encoding="utf8") == "Synthetic weekly report"
    grant = device._rpc(client, "list", {})["grants"][0]
    assert grant["artifact_id"] == artifact and grant["state"] == "delivered"
    assert (
        grant["receipt"]["sha256"] == hashlib.sha256(args.file.read_bytes()).hexdigest()
    )
    assert str(args.file) not in str(grant)


@pytest.mark.parametrize("reason", ["exists", "digest", "revoked"])
def test_save_never_replaces_a_file_or_accepts_stale_authority(
    tmp_path, server, reason
):
    client, alice, _, _ = server
    artifact = _artifact(client, alice)
    args = _args(tmp_path, "save")

    def call(method, params):
        result = device._rpc(client, method, params)
        if method == "pair":
            device._rpc(
                client,
                "save",
                dict(grant_id=result["grant"]["grant_id"], artifact_id=artifact),
            )
        return result

    def download(item):
        if reason == "exists":
            args.file.write_text("keep me", encoding="utf8")
        if reason == "revoked":
            device._rpc(
                client,
                "revoke",
                {"grant_id": device_local.restore(args.state)["grant_id"]},
            )
        return b"unexpected" if reason == "digest" else device._download(client, item)

    if reason == "revoked":
        with pytest.raises(ValueError, match="unconfirmed"):
            device._serve(args, call, download)
    else:
        assert device._serve(args, call, download) == 1
    if reason == "exists":
        assert args.file.read_text(encoding="utf8") == "keep me"
    else:
        assert not args.file.exists()


def test_linked_paths_and_executable_names_rejected(tmp_path):
    with pytest.raises(ValueError):
        device_local.new_target(tmp_path / "file.exe")
    prior = tmp_path / "existing.txt"
    prior.write_text("prior")
    with pytest.raises(ValueError):
        device_local.new_target(prior)
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(prior)
    except OSError:
        # Windows developer mode can be off. A hard link must also be refused.
        link.hardlink_to(prior)
    with pytest.raises(ValueError):
        device._snapshot(link)
    with pytest.raises(ValueError):
        device_local.new_target(link)
    assert prior.read_text() == "prior"


def test_existing_single_use_table_upgrades_on_direct_binding(tmp_path):
    # Pre-upgrade device databases have no mode, operation or parent columns.
    workspace = tmp_path / "space"
    workspace.mkdir()
    grant = uuid4().hex
    with closing(sqlite3.connect(workspace / "devices.sqlite3")) as db, db:
        db.execute("""
            CREATE TABLE grants (
                grant_id TEXT PRIMARY KEY, owner TEXT NOT NULL, key_digest TEXT UNIQUE,
                device_name TEXT, label TEXT, version TEXT, sha256 TEXT,
                expires_at INTEGER, state TEXT, job_id TEXT UNIQUE,
                deadline INTEGER, request_id TEXT, claim_id TEXT, received_at INTEGER,
                content TEXT, denial TEXT
            )
        """)
        db.execute(
            "INSERT INTO grants(grant_id,owner,expires_at,state) VALUES(?,?,?,?)",
            (grant, "owner", int(time()) + 600, "available"),
        )
    with closing(sqlite3.connect(tmp_path / "accounts.sqlite3")) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        devices.bind_job(db, workspace, "owner", grant, "first", int(time()))
    info = devices._action(workspace, "owner", devices._Params())["grants"][0]
    assert (info["mode"], info["operation"], info["job_id"]) == (
        "once",
        "read",
        "first",
    )
    assert info["state"] == "waiting"
    # An offline transfer may preserve the record while discarding credentials.
    discarded = devices._Poll(grant_id=grant, key="k" * 43)
    with pytest.raises(ValueError, match="device unavailable"):
        devices._action(workspace, "owner", discarded)
    with pytest.raises(ValueError):
        devices._schedule(workspace, grant, "second", int(time()) + 60, dispatch=True)


def test_saved_pairing_deadline_is_not_renewed_on_resume(tmp_path, monkeypatch):
    args = _args(tmp_path)
    args.file.write_text("pinned")
    monkeypatch.setattr("builtins.input", lambda _: "YES")
    state = device._consent(args, args.file, device_local.target_scope(args.file))
    device_local.persist(args.state, state)
    monkeypatch.setattr(device, "time", lambda: state["expires_at"])
    with pytest.raises(ValueError, match="scope"):
        device._serve(
            _args(tmp_path, "resume"), lambda *_: pytest.fail("expired pairing")
        )


def _replace_bytes_preserving_metadata(path):
    original = path.stat()
    with path.open("r+b") as stream:
        stream.write(b"X" * original.st_size)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert device.file_version(path.stat(), "same") == device.file_version(
        original, "same"
    )


@pytest.mark.parametrize("interruption", ["resume", "retry"])
def test_saved_receipt_checks_real_bytes_even_when_timestamp_and_size_match(
    tmp_path, server, interruption
):
    client, alice, _, _ = server
    artifact = _artifact(client, alice)
    args = _args(tmp_path, "save")
    attempts = []

    def call(method, params):
        if method == "saved":
            attempts.append(params)
            assert len(attempts) == 1
            if interruption == "resume":
                raise KeyboardInterrupt
            _replace_bytes_preserving_metadata(args.file)
            raise httpx.ReadError("acknowledgement unavailable")
        result = device._rpc(client, method, params)
        if method == "pair":
            device._rpc(
                client,
                "save",
                dict(
                    grant_id=result["grant"]["grant_id"],
                    artifact_id=artifact,
                ),
            )
        return result

    def download(item):
        return device._download(client, item)

    if interruption == "resume":
        with pytest.raises(KeyboardInterrupt):
            device._serve(args, call, download)
        _replace_bytes_preserving_metadata(args.file)
        args = _args(tmp_path, "resume")
    with pytest.raises(ValueError, match="delivery changed"):
        device._serve(args, call, download)
    assert len(attempts) == 1
    assert args.file.read_bytes() == b"X" * len(b"Synthetic weekly report")
    grant = device._rpc(client, "list", {})["grants"][0]
    assert grant["state"] == "waiting" and grant["receipt"] is None


def test_save_checks_created_file_before_persisting_receipt(
    tmp_path, server, monkeypatch
):
    client, alice, _, _ = server
    artifact = _artifact(client, alice)
    args = _args(tmp_path, "save")
    exclusive = device_local.write_once

    def change_after_write(path, scope, payload):
        opened = exclusive(path, scope, payload)
        _replace_bytes_preserving_metadata(path)
        return opened

    def call(method, params):
        result = device._rpc(client, method, params)
        if method == "pair":
            device._rpc(
                client,
                "save",
                dict(
                    grant_id=result["grant"]["grant_id"],
                    artifact_id=artifact,
                ),
            )
        return result

    monkeypatch.setattr(device_local, "write_once", change_after_write)
    assert device._serve(args, call, lambda item: device._download(client, item)) == 1
    assert not (args.state / "receipt").exists()
    grant = device._rpc(client, "list", {})["grants"][0]
    assert grant["state"] == "denied" and grant["receipt"] is None
    assert args.file.read_bytes() == b"X" * len(b"Synthetic weekly report")
