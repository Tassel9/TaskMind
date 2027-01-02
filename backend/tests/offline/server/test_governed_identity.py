"""Offline account and bearer-session lifecycle tests."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from app.server.governed import identity
from app.server.governed.identity import AuthenticationError, IdentityStore

_PASSPHRASE = "synthetic passphrase for tests"


def test_bootstrap_and_workspace_identity(tmp_path):
    path = tmp_path / "new" / "identity.db"
    store = IdentityStore(path)
    assert not store.initialized()
    with pytest.raises(ValueError):
        store.create_user("premature", _PASSPHRASE)
    admin = store.bootstrap("Admin", _PASSPHRASE)
    assert admin.is_admin and IdentityStore(path).initialized()
    with pytest.raises(ValueError):
        IdentityStore(path).bootstrap("another", _PASSPHRASE)
    with pytest.raises(ValueError):
        store.create_user("Ａｄｍｉｎ", _PASSPHRASE)
    member = store.create_user("用户一", _PASSPHRASE)
    assert not member.is_admin
    assert admin.user_id != member.user_id
    assert admin.workspace_id != member.workspace_id
    assert store.login("ADMIN", _PASSPHRASE)[1] == admin
    assert IdentityStore(path).login("用户一", _PASSPHRASE)[1] == member


def test_concurrent_bootstrap_has_one_winner(tmp_path):
    path = tmp_path / "identity.db"

    def bootstrap(name):
        try:
            return IdentityStore(path).bootstrap(name, _PASSPHRASE)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(bootstrap, ("one", "two"))
    assert (first is None) != (second is None)


def test_invalid_enrollment_and_ttl(tmp_path):
    path = tmp_path / "identity.db"
    for ttl in (0, -1, 0.5, True):
        with pytest.raises(ValueError):
            IdentityStore(path, ttl_seconds=ttl)
    store = IdentityStore(path)
    for name in ("", "a/b", "..", "a b", "x" * 65):
        with pytest.raises(ValueError):
            store.bootstrap(name, _PASSPHRASE)
    for password in ("short", " " * 16, "p" * 1025):
        with pytest.raises(ValueError):
            store.bootstrap("sample", password)


def test_sessions_persist_expire_and_revoke_individually(tmp_path, monkeypatch):
    path = tmp_path / "identity.db"
    now = 60_000
    monkeypatch.setattr(identity, "time", lambda: now)
    store = IdentityStore(path, ttl_seconds=60)
    expected = store.bootstrap("sample", _PASSPHRASE)
    first, _ = store.login("sample", _PASSPHRASE)
    second, _ = store.login("sample", _PASSPHRASE)
    assert first != second
    reopened = IdentityStore(path)
    assert reopened.authenticate(first) == expected
    reopened.logout(first)
    now += 59
    assert store.authenticate(second) == expected
    for invalid in (first, "", "bad", "n" * 43, "\ud800"):
        with pytest.raises(AuthenticationError):
            store.authenticate(invalid)
    now += 1
    with pytest.raises(AuthenticationError):
        reopened.authenticate(second)


def test_disable_revokes_all_sessions_and_hides_account_state(tmp_path):
    path = tmp_path / "identity.db"
    store = IdentityStore(path)
    admin = store.bootstrap("owner", _PASSPHRASE)
    owner_session, _ = store.login("owner", _PASSPHRASE)
    store.create_user("member", _PASSPHRASE)
    sessions = [store.login("member", _PASSPHRASE)[0] for _ in range(2)]
    IdentityStore(path).disable("MEMBER")
    for token in sessions:
        with pytest.raises(AuthenticationError):
            store.authenticate(token)
    assert store.authenticate(owner_session) == admin
    messages = []
    for name, secret in (
        ("member", _PASSPHRASE),
        ("unknown", _PASSPHRASE),
        ("owner", "incorrect passphrase"),
    ):
        with pytest.raises(AuthenticationError) as exc:
            store.login(name, secret)
        messages.append(str(exc.value))
        assert name not in messages[-1] and secret not in messages[-1]
    assert len(set(messages)) == 1


def test_throttle_persists_independent_of_username_case(tmp_path, monkeypatch):
    path = tmp_path / "identity.db"
    now = 60_000
    monkeypatch.setattr(identity, "time", lambda: now)
    store = IdentityStore(path)
    admin = store.bootstrap("owner", _PASSPHRASE)
    store.create_user("other", _PASSPHRASE)
    for _ in range(5):
        with pytest.raises(AuthenticationError):
            store.login("OWNER", "incorrect passphrase")
    with pytest.raises(AuthenticationError):
        IdentityStore(path).login("owner", _PASSPHRASE)
    assert store.login("other", _PASSPHRASE)[1].username == "other"
    now += 60
    assert store.login("owner", _PASSPHRASE)[1] == admin


def test_database_stores_salted_verifiers_and_no_cleartext_tokens(tmp_path):
    path = tmp_path / "identity.db"
    store = IdentityStore(path)
    store.bootstrap("owner", _PASSPHRASE)
    store.create_user("member", _PASSPHRASE)
    token, _ = store.login("owner", _PASSPHRASE)
    with closing(sqlite3.connect(path)) as db:
        first, second = db.execute("SELECT salt, verifier FROM users")
    assert first[0] != second[0] and first[1] != second[1]
    data = path.read_bytes()
    assert _PASSPHRASE.encode() not in data and token.encode() not in data


def test_disable_while_verifying_cannot_issue_session(tmp_path, monkeypatch):
    path = tmp_path / "identity.db"
    store = IdentityStore(path)
    store.bootstrap("owner", _PASSPHRASE)
    store.create_user("member", _PASSPHRASE)
    verify = identity._derive

    def disable_during_check(*args):
        IdentityStore(path).disable("member")
        return verify(*args)

    monkeypatch.setattr(identity, "_derive", disable_during_check)
    with pytest.raises(AuthenticationError):
        store.login("member", _PASSPHRASE)
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT 1 FROM sessions").fetchone()


def test_concurrent_failures_reserve_slots_before_hashing(tmp_path, monkeypatch):
    store = IdentityStore(tmp_path / "identity.db")
    store.bootstrap("owner", _PASSPHRASE)
    checks = []

    def reject(*args):
        checks.append(1)
        return bytes(32)

    monkeypatch.setattr(identity, "_derive", reject)

    def try_login(name):
        with pytest.raises(AuthenticationError):
            store.login(name, "incorrect passphrase")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(try_login, ["owner", "OWNER"] * 5))
    assert len(checks) == 5
