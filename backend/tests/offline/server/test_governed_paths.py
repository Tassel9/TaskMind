"""Directory isolation tests use only disposable synthetic server roots."""

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.server.governed import devices, maintenance
from app.server.governed.identity import IdentityStore
from app.server.governed.paths import check_database
from app.server.governed.workspace import GovernedWorkspace


def _permissions(path):
    if os.name != "nt":
        return stat.S_IMODE(path.stat().st_mode)
    import win32security as sec

    acl = sec.GetNamedSecurityInfo(
        str(path),
        sec.SE_FILE_OBJECT,
        sec.DACL_SECURITY_INFORMATION,
    ).GetSecurityDescriptorDacl()
    return [acl.GetAce(i) for i in range(acl.GetAceCount())]


def test_new_data_is_private_and_existing_directory_permissions_survive(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir(mode=0o750)
    before = _permissions(existing)
    IdentityStore(existing / "accounts.sqlite3")
    assert _permissions(existing) == before

    fresh = tmp_path / "fresh"
    IdentityStore(fresh / "accounts.sqlite3")
    policy = _permissions(fresh)
    if os.name == "nt":
        import win32security as sec

        assert len(policy) == 1
        (kind, flags), _, _ = policy[0]
        assert kind == sec.ACCESS_ALLOWED_ACE_TYPE
        assert flags & sec.OBJECT_INHERIT_ACE and flags & sec.CONTAINER_INHERIT_ACE
    else:
        assert not policy & 0o077


@pytest.mark.parametrize(
    "name",
    [
        "accounts.sqlite3",
        "accounts.sqlite3.owner.lock",
        "accounts.sqlite3-journal",
        "accounts.sqlite3-wal",
        "accounts.sqlite3-shm",
        "workspace.db",
        "devices.sqlite3",
    ],
)
def test_shared_storage_rejected_before_sqlite_opens(tmp_path, name):
    first = tmp_path / "first"
    first.mkdir()
    second = tmp_path / "second"
    second.mkdir()
    source = first / name
    source.write_bytes(b"synthetic unrelated data")
    (second / name).hardlink_to(source)

    with pytest.raises(ValueError):
        if name.startswith("accounts"):
            IdentityStore(second / "accounts.sqlite3")
        else:
            GovernedWorkspace(second)
    if name == "devices.sqlite3":
        with pytest.raises(ValueError):
            devices._action(second, "member", devices._Params())
    assert source.read_bytes() == b"synthetic unrelated data"


def test_snapshot_only_accepts_registered_workspaces(tmp_path):
    server = tmp_path / "server"
    accounts = IdentityStore(server / "accounts.sqlite3")
    admin = accounts.bootstrap("owner", "temporary sample passphrase")
    copy = tmp_path / "backup"
    maintenance.backup(server, copy)

    # A valid-looking directory name conveys no ownership, even if its bytes
    # match a freshly computed manifest.
    unowned = "0" * 32
    assert admin.workspace_id != unowned
    for root in (server, copy):
        document = root / "spaces" / unowned / "files" / "example.txt"
        document.parent.mkdir(parents=True)
        document.write_text("synthetic data", encoding="utf8")
    (copy / "manifest.json").write_text(
        json.dumps({"format": 1, "files": maintenance._digests(copy)}),
        encoding="utf8",
    )
    with pytest.raises(ValueError, match="registered owner"):
        maintenance.backup(server, tmp_path / "another")
    assert not (tmp_path / "another").exists()
    with pytest.raises(ValueError, match="registered owner"):
        maintenance.restore(copy, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()


@pytest.mark.parametrize("replacement", ["gone", "regular", "hardlink", "unlinked"])
def test_sqlite_sidecar_unlinked_during_stat(tmp_path, monkeypatch, replacement):
    path = tmp_path / "accounts.sqlite3"
    journal = tmp_path / "accounts.sqlite3-journal"
    journal.write_bytes(b"synthetic")
    original = Path.lstat
    calls = 0

    def racing_stat(item):
        nonlocal calls
        if item == journal:
            calls += 1
            if calls == 1 or replacement == "unlinked":
                snapshot = original(item)
                if replacement == "gone":
                    journal.unlink()
                elif replacement == "hardlink":
                    (tmp_path / "shared").hardlink_to(journal)
                return SimpleNamespace(st_mode=snapshot.st_mode, st_nlink=0)
        return original(item)

    monkeypatch.setattr(Path, "lstat", racing_stat)
    if replacement in ("hardlink", "unlinked"):
        with pytest.raises(ValueError, match="unexpected link"):
            check_database(path)
    else:
        check_database(path)
    assert calls == 2
