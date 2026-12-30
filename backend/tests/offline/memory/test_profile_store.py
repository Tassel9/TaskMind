"""合成资料。非 Windows 路径使用进程内测试替身，不产生可复用密钥。"""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.memory import profile
from app.memory.profile import (
    PROFILE_FIELDS,
    ProfileConflict,
    ProfileError,
    ProfileInputError,
    ProfileStore,
)
from app.server.rpc import (
    INVALID_STATE,
    JsonRpcError,
    RpcContext,
    RpcErrorCode,
    build_dispatcher,
)

EMAIL = "synthetic-fiction-241@example.invalid"
ADDRESS = "虚构测试路 241 号"


class TokenCipher:
    """Random handles resolve only with the original field binding."""

    def __init__(self, owner="synthetic-owner"):
        self.owner = owner
        self.records = {}
        self.reads = []

    def protect(self, data, entropy):
        handle = uuid4().bytes
        self.records[handle, entropy] = data
        return handle

    def unprotect(self, data, entropy):
        self.reads.append(entropy)
        return self.records[data, entropy]


@pytest.fixture
async def store(tmp_path):
    instance = ProfileStore(tmp_path / "app.db", cipher=TokenCipher())
    await instance.initialize()
    return instance


async def test_fields_independent_cas_and_reopen(tmp_path):
    assert PROFILE_FIELDS == (
        "姓名",
        "称呼",
        "手机",
        "邮箱",
        "城市",
        "地址",
        "邮编",
        "单位",
        "职业",
        "学校",
    )
    db = tmp_path / "app.db"
    cipher = TokenCipher()
    local = ProfileStore(db, cipher=cipher)
    await local.initialize()
    cipher.reads.clear()
    assert await local.list_fields() == (0, ())
    assert await local.update(
        {"地址": ADDRESS, "邮箱": f" {EMAIL} "}, expected_revision=0
    ) == (1, ("邮箱", "地址"))
    assert await local.list_fields() == (1, ("邮箱", "地址"))
    assert not cipher.reads
    assert await local.read(["城市", "邮箱"]) == (1, {"邮箱": EMAIL})
    assert len(cipher.reads) == 1
    assert EMAIL.encode() not in db.read_bytes()
    assert ADDRESS.encode() not in db.read_bytes()

    reopened = ProfileStore(db, cipher=cipher)
    await reopened.initialize()
    assert await reopened.read(("地址",)) == (1, {"地址": ADDRESS})
    assert await reopened.update({"地址": None, "邮箱": None}, expected_revision=1) == (
        2,
        (),
    )
    with pytest.raises(ProfileConflict):
        await local.update({"邮箱": EMAIL}, expected_revision=1)
    assert await local.read(PROFILE_FIELDS) == (2, {})


async def test_owner_and_database_isolation(store, tmp_path):
    await store.update({"地址": ADDRESS}, expected_revision=0)
    other = ProfileStore(store.database, cipher=TokenCipher("synthetic-other"))
    await other.initialize()
    assert await other.read(["地址"]) == (0, {})
    await other.update({"城市": "虚构城市"}, expected_revision=0)
    assert await store.list_fields() == (1, ("地址",))
    copy = tmp_path / "copy.db"
    shutil.copyfile(store.database, copy)
    moved = ProfileStore(copy, cipher=TokenCipher())
    await moved.initialize()
    assert await moved.list_fields() == (0, ())
    assert await store.read(["地址"]) == (1, {"地址": ADDRESS})


async def test_two_connections_one_winner(store):
    other = ProfileStore(store.database, cipher=store._cipher)
    await other.initialize()
    results = await asyncio.gather(
        store.update({"城市": "虚构甲城"}, expected_revision=0),
        other.update({"城市": "虚构乙城"}, expected_revision=0),
        return_exceptions=True,
    )
    assert results.count((1, ("城市",))) == 1
    assert sum(isinstance(r, ProfileConflict) for r in results) == 1
    assert await store.read(["城市"]) == await other.read(["城市"])


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"证件": EMAIL},
        {"邮箱": 1},
        {"地址": ""},
        {"姓名": "   "},
        {"地址": "a" * 501},
        {"手机": "0" * 41},
        {"城市": "\t隐含"},
        {"称呼": "测试\x00"},
        {"邮编": "123\r\n"},
        {"学校": "测试\u2028"},
        {"学校": "测试\u202e"},
        {"单位": "\udc00"},
        {"职业": []},
    ],
)
async def test_invalid_update_is_atomic(store, bad):
    with pytest.raises(ProfileInputError) as exc:
        await store.update(bad, expected_revision=0)
    assert EMAIL not in str(exc.value)
    assert await store.list_fields() == (0, ())


@pytest.mark.parametrize("fields", [[], ["邮箱", "邮箱"], ["证件"], "邮箱", [None]])
async def test_read_requires_explicit_known_fields(store, fields):
    with pytest.raises(ProfileInputError):
        await store.read(fields)


async def test_crypto_failure_rolls_back_multi_field_update(store, monkeypatch):
    await store.update({"邮箱": EMAIL}, expected_revision=0)

    def fail(*args):
        raise RuntimeError(ADDRESS)

    monkeypatch.setattr(store._cipher, "protect", fail)
    with pytest.raises(ProfileError) as exc:
        await store.update({"邮箱": None, "地址": ADDRESS}, expected_revision=1)
    assert ADDRESS not in str(exc.value)
    assert await store.read(PROFILE_FIELDS) == (1, {"邮箱": EMAIL})


async def test_missing_dependency_fails_closed(tmp_path, monkeypatch):
    def unavailable():
        raise ImportError(EMAIL)

    monkeypatch.setattr(profile, "_WindowsDPAPI", unavailable)
    store = ProfileStore(tmp_path / "app.db")
    with pytest.raises(ProfileError) as exc:
        await store.initialize()
    assert EMAIL not in str(exc.value)
    with pytest.raises(ProfileError):
        await store.update({"邮箱": EMAIL}, expected_revision=0)
    assert not store.database.exists()


async def test_default_system_cipher(tmp_path):
    db = tmp_path / "system.db"
    local = ProfileStore(db)
    if os.name != "nt":
        with pytest.raises(ProfileError):
            await local.initialize()
        return
    await local.initialize()
    await local.update({"邮箱": EMAIL, "地址": ADDRESS}, expected_revision=0)
    reopened = ProfileStore(db)
    await reopened.initialize()
    assert await reopened.read(["邮箱"]) == (1, {"邮箱": EMAIL})
    assert EMAIL.encode() not in db.read_bytes()
    assert ADDRESS.encode() not in db.read_bytes()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE profile_fields SET encrypted=(SELECT encrypted FROM "
            "profile_fields WHERE field='邮箱') WHERE field='地址'"
        )
    with pytest.raises(ProfileError):
        await reopened.read(["地址"])
    assert await reopened.read(["邮箱"]) == (1, {"邮箱": EMAIL})


def context(store, *, session="verified", closed=False):
    return RpcContext(
        SimpleNamespace(profile_store=store),
        SimpleNamespace(desktop_session=session, is_closed=closed),
    )


async def test_rpc_scope_and_conflict(store):
    ctx = context(store)
    call = build_dispatcher().dispatch
    args = {"expected_revision": 0, "changes": {"邮箱": EMAIL, "地址": ADDRESS}}
    expected = {"revision": 1, "fields": ["邮箱", "地址"]}
    assert await call("profile.update", args, ctx) == expected
    assert await call("profile.list", {}, ctx) == expected
    assert await call("profile.read", {"fields": ["邮箱", "城市"]}, ctx) == {
        "revision": 1,
        "values": {"邮箱": EMAIL},
    }
    with pytest.raises(JsonRpcError) as exc:
        await call("profile.update", args, ctx)
    assert exc.value.code == INVALID_STATE
    assert EMAIL not in str(exc.value)
    clear = {"expected_revision": 1, "changes": {"邮箱": None}}
    assert await call("profile.update", clear, ctx) == {
        "revision": 2,
        "fields": ["地址"],
    }


@pytest.mark.parametrize("method", ["profile.list", "profile.read", "profile.update"])
async def test_rpc_rejects_missing_and_stale_sessions_before_parsing(store, method):
    for ctx in (context(store, session=None), context(store, closed=True)):
        with pytest.raises(JsonRpcError) as exc:
            await build_dispatcher().dispatch(method, {"unexpected": EMAIL}, ctx)
        assert exc.value.code == INVALID_STATE
        assert EMAIL not in str(exc.value)


@pytest.mark.parametrize(
    "method,args",
    [
        ("list", {"owner": EMAIL}),
        ("read", {"fields": ["邮箱"], "scope": EMAIL}),
        ("read", {"fields": "邮箱"}),
        ("read", {"fields": [EMAIL]}),
        ("read", {"fields": ["邮箱", "邮箱"]}),
        ("update", {"expected_revision": False, "changes": {"邮箱": EMAIL}}),
        ("update", {"expected_revision": -1, "changes": {"邮箱": EMAIL}}),
        ("update", {"expected_revision": "0", "changes": {"邮箱": EMAIL}}),
        ("update", {"expected_revision": 0, "changes": {"邮箱": EMAIL, "城市": ""}}),
        ("update", {"expected_revision": 0, "changes": {"邮箱": 42}}),
    ],
)
async def test_rpc_strict_and_redacted(store, caplog, method, args):
    with pytest.raises(JsonRpcError) as exc:
        await build_dispatcher().dispatch(f"profile.{method}", args, context(store))
    assert exc.value.code == RpcErrorCode.INVALID_PARAMS
    assert EMAIL not in str(exc.value.to_body()) + caplog.text
    assert await store.list_fields() == (0, ())


async def test_rpc_connection_changed_during_read(store, monkeypatch):
    ctx = context(store)

    async def read(fields):
        ctx.connection.desktop_session = "different"
        return 1, {"邮箱": EMAIL}

    monkeypatch.setattr(store, "read", read)
    with pytest.raises(JsonRpcError) as exc:
        await build_dispatcher().dispatch("profile.read", {"fields": ["邮箱"]}, ctx)
    assert exc.value.code == INVALID_STATE
    assert EMAIL not in str(exc.value)


async def test_rpc_closed_during_write_rolls_back(store, monkeypatch):
    ctx = context(store)
    started, release = threading.Event(), threading.Event()
    encrypt = store._cipher.protect

    def pause(data, entropy):
        started.set()
        assert release.wait(timeout=4)
        return encrypt(data, entropy)

    monkeypatch.setattr(store._cipher, "protect", pause)
    args = {"expected_revision": 0, "changes": {"邮箱": EMAIL}}
    updating = asyncio.create_task(
        build_dispatcher().dispatch("profile.update", args, ctx)
    )
    try:
        assert await asyncio.to_thread(started.wait, 3)
        ctx.connection.is_closed = True
    finally:
        release.set()
    with pytest.raises(JsonRpcError) as exc:
        await updating
    assert exc.value.code == INVALID_STATE
    assert await store.list_fields() == (0, ())


async def test_rpc_unavailable_or_unexpected_error_is_redacted(
    store, caplog, monkeypatch
):
    async def fail():
        raise RuntimeError(EMAIL)

    monkeypatch.setattr(store, "list_fields", fail)
    for service in (None, store):
        with pytest.raises(JsonRpcError) as exc:
            await build_dispatcher().dispatch("profile.list", {}, context(service))
        assert exc.value.code == INVALID_STATE
        assert EMAIL not in str(exc.value.to_body()) + caplog.text
