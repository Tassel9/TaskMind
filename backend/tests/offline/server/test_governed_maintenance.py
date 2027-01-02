"""Offline snapshot and import exercises use temporary users and files only."""

import asyncio
import json
import os
import sqlite3
from contextlib import closing
from time import time

import pytest

from app.run.ownership import DatabaseInUseError, DatabaseOwner
from app.server.governed import devices, maintenance
from app.server.governed.identity import AuthenticationError, IdentityStore
from app.server.governed.journal import Journal
from app.server.governed.workspace import GovernedWorkspace

_PASSWORD = "test-only example passphrase"


@pytest.fixture
def data(tmp_path):
    root = tmp_path / "server"
    accounts = IdentityStore(root / "accounts.sqlite3")
    alice = accounts.bootstrap("alice", _PASSWORD)
    return root, accounts, alice


async def test_restore_invalidates_sessions_grants_and_dispatch(tmp_path, data):
    root, accounts, alice = data
    token, _ = accounts.login("alice", _PASSWORD)
    space = GovernedWorkspace(root / "spaces" / alice.workspace_id)
    await space.initialize()
    await space.task_store.create(title="plan", owner_conversation_id="sample")
    (space.workspace_root / "sample.txt").write_text("sample", encoding="utf8")
    item = await space.artifact_service.publish_file(path="sample.txt")
    devices._action(
        space.root,
        alice.user_id,
        devices._Pair(
            device_name="test",
            label="file",
            version="a" * 64,
            sha256="b" * 64,
            key_digest="c" * 64,
            expires_at=int(time()) + 600,
        ),
    )
    await space.close()

    jobs = Journal(root / "accounts.sqlite3")
    states = ["reserving", "queued", "running", "publishing", "waiting_device"]
    for status in states:
        job = jobs.request(
            alice, "job.submit", {"title": "task", "description": ""}, "v1"
        )
        if status != "queued":
            jobs.change(job, status)
    job = jobs.request(
        alice, "job.submit", {"title": "pending", "description": ""}, "v1"
    )
    jobs.change(job, "pending", expires_at=int(time()) + 3600, draft="draft")
    archive = tmp_path / "archive"
    target = tmp_path / "restored"
    (root / "service.env").write_text("excluded", encoding="utf8")
    maintenance.backup(root, archive)
    assert not (archive / "service.env").exists()
    assert not (archive / "accounts.sqlite3").exists()
    assert maintenance.restore(archive, target) == len(states)
    if os.name == "posix":
        assert target.stat().st_mode & 0o077 == archive.stat().st_mode & 0o077 == 0
    restored = IdentityStore(target / "accounts.sqlite3")
    with pytest.raises(AuthenticationError):
        restored.authenticate(token)
    assert accounts.authenticate(token) == alice
    assert restored.login("alice", _PASSWORD)[1] == alice
    journal = Journal(target / "accounts.sqlite3")
    assert not journal.due("v1")
    assert [row["status"] for row in journal.list(alice)].count("review") == len(states)
    assert journal.get(alice, job["id"])["draft"] == "draft"
    result = journal.request(
        alice,
        "job.decide",
        {
            "job_id": job["id"],
            "decision": "approve",
            "request_key": "new-approval",
        },
        "v1",
    )
    assert result["status"] == "publishing"
    restored_space = GovernedWorkspace(target / "spaces" / alice.workspace_id)
    await restored_space.initialize()
    assert len(await restored_space.task_store.list()) == 1
    managed = restored_space.artifact_service.read_managed(item, max_content_bytes=12)
    assert managed.content == b"sample"
    listing = devices._action(restored_space.root, alice.user_id, devices._Params())
    assert listing["grants"][0]["state"] == "revoked"
    await restored_space.close()


def test_snapshot_includes_committed_wal(tmp_path, data):
    root, _, _ = data
    archive = tmp_path / "snapshot"
    with closing(sqlite3.connect(root / "accounts.sqlite3")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE example (value TEXT)")
        db.execute("INSERT INTO example VALUES ('test')")
        db.commit()
        maintenance.backup(root, archive)
    with closing(sqlite3.connect(archive / "accounts.snapshot")) as db:
        assert db.execute("SELECT * FROM example").fetchall() == [("test",)]


def test_active_owner_existing_paths_and_overlaps_rejected(tmp_path, data):
    root, _, _ = data
    archive = tmp_path / "copy"
    owner = DatabaseOwner(root / "accounts.sqlite3")
    owner.acquire()
    try:
        with pytest.raises(DatabaseInUseError):
            maintenance.backup(root, archive)
    finally:
        owner.release()
    assert not archive.exists()
    with pytest.raises(ValueError):
        maintenance.backup(root, root / "copy")
    maintenance.backup(root, archive)
    with pytest.raises(FileExistsError):
        maintenance.backup(root, archive)
    with pytest.raises(FileExistsError):
        maintenance.restore(archive, root)
    with pytest.raises(ValueError):
        maintenance.restore(archive, archive / "data")


def test_hardlink_and_digest_mismatch_fail_closed(tmp_path, data):
    root, _, _ = data
    a = tmp_path / "a"
    b = tmp_path / "b"
    maintenance.backup(root, a)
    (root / "linked").hardlink_to(a / "manifest.json")
    with pytest.raises(ValueError):
        maintenance.backup(root, b)
    assert not b.exists()
    (root / "linked").unlink()
    (a / "accounts.snapshot").write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        maintenance.restore(a, b)
    assert not b.exists()
    # A matching manifest still cannot turn invalid bytes into a server.
    (a / "manifest.json").write_text(
        json.dumps({"format": 1, "files": maintenance._digests(a)}), encoding="utf8"
    )
    with pytest.raises(sqlite3.DatabaseError):
        maintenance.restore(a, b)
    assert not (b / "accounts.sqlite3").exists()


def test_preview_and_explicit_private_copy(tmp_path, data, monkeypatch, capsys):
    root, accounts, alice = data
    bob = accounts.create_user("bob", _PASSWORD)
    file = tmp_path / "sample.csv"
    file.write_text("a,b\n1,2", encoding="utf8")
    assert maintenance.main(["preview", "--file", str(file)]) == 0
    assert not (root / "spaces").exists()
    answers = iter(["bob", "alice", "alice", "alice"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(maintenance.getpass, "getpass", lambda _: _PASSWORD)
    command = ["import", "--data-dir", str(root), "--file", str(file)]
    assert maintenance.main(command) == 1
    assert not (root / "spaces" / bob.workspace_id).exists()
    assert maintenance.main(command) == 0
    assert _PASSWORD not in capsys.readouterr().out
    private = GovernedWorkspace(root / "spaces" / alice.workspace_id)
    rows = asyncio.run(private.artifact_store.list(conversation_id="imported"))
    assert len(rows) == 1 and rows[0].filename == file.name
    assert (
        private.artifact_service.read_managed(rows[0], max_content_bytes=64).content
        == file.read_bytes()
    )
    with closing(sqlite3.connect(root / "accounts.sqlite3")) as db:
        assert not db.execute("SELECT * FROM sessions").fetchall()
