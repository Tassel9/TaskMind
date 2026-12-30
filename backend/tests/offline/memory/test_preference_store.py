"""Contract of the evidence ledger, independent of extraction and generation."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.memory.preferences import store as storage
from app.memory.preferences.store import (
    PreferenceConflict,
    PreferenceError,
    PreferenceStore,
)
from app.server.rpc import (
    INVALID_STATE,
    JsonRpcError,
    RpcContext,
    RpcErrorCode,
    build_dispatcher,
)


class TokenCipher:
    """Opaque references to test-only, in-process values."""

    def __init__(self, owner="synthetic"):
        self.owner = owner
        self.data = {}

    def protect(self, data, entropy):
        token = uuid4().bytes
        self.data[token, entropy] = data
        return token

    def unprotect(self, data, entropy):
        return self.data[data, entropy]


@pytest.fixture
async def store(tmp_path):
    instance = PreferenceStore(tmp_path / "app.db", tmp_path, cipher=TokenCipher())
    await instance.initialize()
    await instance.change("enable", 0)
    return instance


async def record(store, i, kind="choose", value="orange", **extra):
    rev = (await store.snapshot())["revision"]
    params = {
        "expected_revision": rev,
        "input_id": f"input-{i}",
        "task_id": f"task-{i}",
        "conversation_id": f"session-{i}",
        "kind": kind,
        "scope": "synthetic-scope",
        "field": "synthetic-field",
        "value": value,
    }
    return await store.observe(**(params | extra))


def sole(snapshot):
    (item,) = snapshot["items"]
    return item


@pytest.mark.parametrize(
    "cipher",
    [
        TokenCipher(),
        pytest.param(None, marks=pytest.mark.skipif(os.name != "nt", reason="Windows")),
    ],
)
async def test_partition_binding_reopen_and_encryption(tmp_path, cipher):
    db = tmp_path / "host.db"
    root = tmp_path / "workspace"
    store = PreferenceStore(db, root, cipher=cipher)
    with pytest.raises(PreferenceError):
        await store.snapshot()
    await store.initialize()
    initial = {"enabled": False, "auto_apply": False, "revision": 0, "items": []}
    assert await record(store, 0) == initial
    await store.change("enable", 0)
    state = await record(store, 1, "declare", "测试值 orange")
    raw = db.read_bytes()
    for token in (
        "测试值",
        "orange",
        "synthetic-scope",
        "synthetic-field",
        "session-1",
    ):
        assert token.encode() not in raw
    reopened = PreferenceStore(db, root, cipher=cipher)
    await reopened.initialize()
    assert reopened.partition == store.partition
    assert await reopened.snapshot() == state
    moved = tmp_path / "copy.db"
    shutil.copyfile(db, moved)
    for other in (
        PreferenceStore(moved, root, cipher=cipher),
        PreferenceStore(db, root / "other", cipher=cipher),
        PreferenceStore(db, root, cipher=TokenCipher("other")),
    ):
        await other.initialize()
        assert other.partition != store.partition
        assert await other.snapshot() == initial


async def test_three_of_four_latest_agrees_and_independent_tasks(store):
    first = await record(store, 1)
    assert await record(store, 1, expected_revision=1) == first
    assert sole(await record(store, 2, task_id="task-1"))["support"] == 1
    await record(store, 3, value="green")
    assert sole(await record(store, 4))["state"] == "observing"
    active = sole(await record(store, 5))
    assert active["choices"] == 3 and active["state"] == "active"
    other = sole(await record(store, 6, value="green"))
    assert other["state"] == "paused" and other["support"] == 2


async def test_correct_twice_reverse_and_reject(store):
    await record(store, 1, "correct")
    duplicate = sole(await record(store, 2, "correct", task_id="task-1"))
    assert duplicate["corrections"] == 1
    active = sole(await record(store, 3, "correct"))
    assert active["corrections"] == 2 and active["state"] == "active"
    pause = sole(await record(store, 4, "correct", "green"))
    assert pause["state"] == "paused" and pause["support"] == 1
    reversed_item = sole(await record(store, 5, "correct", "green"))
    assert reversed_item["value"] == "green" and reversed_item["state"] == "active"
    rejected = sole(await record(store, 6, "reject", ""))
    assert rejected["state"] == "paused" and not rejected["value"]
    assert rejected["support"] == 0
    assert sole(await record(store, 7, "correct", "green"))["support"] == 1


async def test_explicit_declarations_override_inference_no_resurrection(store):
    await record(store, 1, "correct")
    await record(store, 2, "correct")
    item = sole(await record(store, 3, "declare", "green"))
    assert item["state"] == "active" and item["source"] == "declared"
    assert sole(await record(store, 4))["value"] == "green"
    paused = sole(await record(store, 5, "correct"))
    assert paused["value"] == "green" and paused["state"] == "paused"
    assert sole(await record(store, 6, "correct"))["state"] == "paused"
    assert sole(await record(store, 7, "declare"))["state"] == "active"
    await store.delete_conversation("session-7")
    assert (await store.snapshot())["items"] == []


async def test_global_and_field_controls(store):
    one = await record(store, 1, "declare")
    key = sole(one)["id"]
    stopped = await store.change("stop", one["revision"], key)
    item = sole(stopped)
    assert not item["value"] and not item["support"] and item["state"] == "disabled"
    assert await record(store, 2, "declare") == stopped
    assert await record(store, 3, "forget", "") == stopped
    fresh = await store.change("resume", stopped["revision"], key)
    assert fresh["items"] == [] and await record(store, 1, "declare") == fresh
    new = await record(store, 4)
    assert sole(new)["id"] != key
    disabled = await store.change("disable", new["revision"])
    assert not disabled["enabled"] and await record(store, 5) == disabled
    forgotten = await store.change("forget", disabled["revision"], sole(new)["id"])
    assert not forgotten["items"]
    await store.change("enable", forgotten["revision"])
    assert not (await record(store, 4))["items"]
    assert sole(await record(store, 6))["support"] == 1


async def test_expiry_removal_recomputes_without_renewing_from_reads(store):
    now = 1.0
    store._clock = lambda: now
    await record(store, 1, "correct")
    now += 30
    await record(store, 2, "correct")
    state = await record(store, 2, "declare", field="other")
    assert len(state["items"]) == 2
    now = 90 * 86400
    assert await store.snapshot() == state
    now += 1
    expired = await store.snapshot()
    assert expired["revision"] > state["revision"]
    assert expired["items"][0]["state"] == "observing"
    assert expired["items"][0]["support"] == 1
    now *= 100
    assert sole(await store.snapshot())["source"] == "declared"


async def test_delete_fences_late_replies_and_recalculates(store):
    await record(store, 1, "correct")
    await record(store, 2, "correct")
    await store.delete_conversation("session-2")
    item = sole(await store.snapshot())
    assert item["state"] == "observing" and item["support"] == 1
    await store.delete_conversation("session-3")
    deleted = await store.snapshot()
    assert await record(store, 3, "correct") == deleted
    await store.delete_conversation("session-3")
    assert await store.snapshot() == deleted


async def test_concurrent_edits_stale_operations_and_disconnect_rollback(store):
    other = PreferenceStore(store.database, store.workspace, cipher=store._cipher)
    await other.initialize()
    results = await asyncio.gather(
        record(store, 1, "declare", expected_revision=1),
        record(other, 2, "declare", expected_revision=1),
        return_exceptions=True,
    )
    assert sum(isinstance(r, PreferenceConflict) for r in results) == 1
    current = await store.snapshot()
    assert current == await other.snapshot()
    with pytest.raises(PreferenceConflict):
        await store.change("stop", 1, sole(current)["id"])
    with pytest.raises(PreferenceError):
        await store.change(
            "disable", current["revision"], still_connected=lambda: False
        )
    with pytest.raises(PreferenceError):
        await record(store, 3, "forget", "", still_connected=lambda: False)
    assert await store.snapshot() == current


async def test_capacity_never_discards_declarations_or_disables_controls(
    store, monkeypatch
):
    monkeypatch.setattr(storage, "_MAX_FIELDS", 1)
    one = await record(store, 1, "declare")
    with pytest.raises(PreferenceError):
        await record(store, 2, field="other")
    assert await store.snapshot() == one
    await record(store, 3, "forget", "")
    assert sole(await record(store, 4, field="other"))["field"] == "other"


@pytest.mark.parametrize(
    "params",
    [
        {"scope": ""},
        {"field": None},
        {"conversation_id": " "},
        {"value": "hidden\ncontrol"},
        {"kind": "not-an-action"},
        {"value": "x" * 129},
        {"expected_revision": True},
    ],
)
async def test_invalid_edits_leave_no_trace(store, params):
    with pytest.raises(PreferenceError):
        await record(store, 1, **params)
    assert await store.snapshot() == {
        "enabled": True,
        "auto_apply": False,
        "items": [],
        "revision": 1,
    }


def context(store, *, session="verified", closed=False):
    return RpcContext(
        SimpleNamespace(preference_store=store),
        SimpleNamespace(desktop_session=session, is_closed=closed),
    )


async def test_desktop_controls_no_direct_evidence_submission(store):
    ctx = context(store)
    dispatcher = build_dispatcher()
    assert not dispatcher.has_method("preference.observe")
    call = dispatcher.dispatch
    state = await record(store, 1, "declare")
    assert await call("preference.list", {}, ctx) == state
    args = {"action": "stop", "expected_revision": 2, "item_id": sole(state)["id"]}
    result = await call("preference.change", args, ctx)
    assert sole(result)["state"] == "disabled" and not sole(result)["value"]
    with pytest.raises(JsonRpcError) as exc:
        await call("preference.change", args, ctx)
    assert exc.value.code == INVALID_STATE and "刷新" in str(exc.value)
    args.update(action="resume", expected_revision=3)
    assert not (await call("preference.change", args, ctx))["items"]
    state = await record(store, 2)
    args.update(action="forget", expected_revision=5, item_id=sole(state)["id"])
    assert not (await call("preference.change", args, ctx))["items"]
    for rev, action in [(6, "disable"), (7, "enable")]:
        args = {"action": action, "expected_revision": rev}
        result = await call("preference.change", args, ctx)
        assert result["enabled"] == (action == "enable")


async def test_rpc_auto_requires_opt_in_and_disabling_resets_it(store):
    ctx = context(store)
    call = build_dispatcher().dispatch

    async def change(action, rev, **extra):
        params = {"action": action, "expected_revision": rev, **extra}
        return await call("preference.change", params, ctx)

    assert not (await call("preference.list", {}, ctx))["auto_apply"]
    assert (await change("auto_on", 1))["auto_apply"]
    with pytest.raises(JsonRpcError) as exc:
        await change("auto_off", 1)
    assert exc.value.code == INVALID_STATE
    assert not (await change("auto_off", 2))["auto_apply"]
    assert (await change("auto_on", 3))["auto_apply"]
    disabled = await change("disable", 4)
    assert not disabled["auto_apply"] and not disabled["enabled"]
    with pytest.raises(JsonRpcError) as exc:
        await change("auto_on", 5)
    assert exc.value.code == INVALID_STATE
    assert not (await change("enable", 5))["auto_apply"]
    item = sole(await record(store, 1))
    paused = await change("pause_auto", 7, item_id=item["id"])
    assert sole(paused)["auto_paused"]
    allowed = await change("allow_auto", 8, item_id=item["id"])
    assert not sole(allowed)["auto_paused"] and not allowed["auto_apply"]


async def test_existing_encrypted_ledger_defaults_auto_off(store):
    before = await record(store, 1)
    # The pre-opt-in document contains neither control. Preserve its revision.
    data = store._cipher.data
    for key, raw in data.items():
        if raw != b"ready":
            doc = json.loads(raw)
            doc.pop("auto_apply", None)
            for item in doc["items"].values():
                item.pop("auto_paused", None)
            data[key] = json.dumps(doc).encode()
    reopened = PreferenceStore(store.database, store.workspace, cipher=store._cipher)
    await reopened.initialize()
    assert await reopened.snapshot() == before
    assert not before["auto_apply"] and not sole(before)["auto_paused"]


async def test_shadow_eligibility_uses_latest_independent_surviving_decisions(store):
    assert sole(await record(store, 1))["strategies"] == ["L1"]
    await record(store, 2, value="green")
    assert sole(await record(store, 3))["strategies"] == ["L1"]
    assert sole(await record(store, 4))["strategies"] == ["L1", "L2a", "L2b"]
    assert sole(await record(store, 5, value="green"))["strategies"] == []
    await store.delete_conversation("session-5")
    assert sole(await store.snapshot())["strategies"] == []
    new = await record(store, 6, "declare")
    assert sole(new)["strategies"] == []
    with pytest.raises(PreferenceConflict):
        await store.change("pause_auto", new["revision"], sole(new)["id"])


async def test_shadow_corrections_and_rejection(store):
    await record(store, 1, "correct")
    edit = await record(store, 2, "correct", task_id="task-1")
    assert sole(edit)["strategies"] == ["L1"]
    correct = await record(store, 3, "correct")
    assert sole(correct)["strategies"] == ["L1", "L2b"]
    assert sole(await record(store, 4, "reject", ""))["strategies"] == []
    assert sole(await record(store, 5, "correct", "green"))["strategies"] == []
    assert sole(await record(store, 6, "correct", "green"))["strategies"] == [
        "L1",
        "L2b",
    ]
    await store.delete_conversation("session-6")
    remaining = await store.snapshot()
    assert sole(remaining)["strategies"] == ["L1"]
    disabled = await store.change("disable", remaining["revision"])
    assert sole(disabled)["strategies"] == []
    stopped = await store.change("stop", disabled["revision"], sole(remaining)["id"])
    assert sole(stopped)["strategies"] == []
    with pytest.raises(PreferenceConflict):
        await store.change("allow_auto", stopped["revision"], sole(stopped)["id"])


async def test_pause_persists_independently_from_learning_and_global_opt_in(store):
    await store.change("auto_on", 1)
    await record(store, 1, "correct")
    current = await record(store, 2, "correct")
    item = sole(current)
    key = item["id"]
    paused = await store.change("pause_auto", current["revision"], key)
    after = sole(paused)
    assert after == item | {"auto_paused": True, "revision": paused["revision"]}
    with pytest.raises(PreferenceConflict):
        await store.change("allow_auto", current["revision"], key)
    reopened = PreferenceStore(store.database, store.workspace, cipher=store._cipher)
    await reopened.initialize()
    assert await reopened.snapshot() == paused
    updated = await record(reopened, 3)
    assert sole(updated)["auto_paused"] and sole(updated)["support"] == 3
    assert sole(updated)["strategies"] == ["L1", "L2a", "L2b"]
    enabled = await store.change("allow_auto", updated["revision"], key)
    assert enabled["auto_apply"] and not sole(enabled)["auto_paused"]
    assert sole(enabled)["support"] == 3


async def test_silent_reads_never_refresh_evidence_or_cancel_opt_out(store):
    now = 100.0
    store._clock = lambda: now
    await store.change("auto_on", 1)
    await record(store, 1, "correct")
    initial = await record(store, 2, "correct")
    for _ in range(100):
        now += 3600
        assert await store.snapshot() == initial
    await store.change("pause_auto", initial["revision"], sole(initial)["id"])
    now += 90 * 86400
    empty = sole(await store.snapshot())
    assert not empty["value"] and not empty["support"] and empty["strategies"] == []
    assert empty["auto_paused"]
    await record(store, 3, "correct")
    again = sole(await record(store, 4, "correct"))
    assert again["auto_paused"] and again["support"] == 2
    await store.delete_conversation("session-3")
    await store.delete_conversation("session-4")
    cleared = await store.snapshot()
    assert sole(cleared)["auto_paused"] and not sole(cleared)["value"]
    assert not (await store.change("allow_auto", cleared["revision"], again["id"]))[
        "items"
    ]


@pytest.mark.parametrize("method", ["list", "change"])
async def test_rpc_requires_live_session_before_parsing(store, method):
    for ctx in (context(store, session=None), context(store, closed=True)):
        with pytest.raises(JsonRpcError) as exc:
            await build_dispatcher().dispatch(
                f"preference.{method}", {"unexpected": "secret"}, ctx
            )
        assert exc.value.code == INVALID_STATE and "secret" not in str(exc.value)


@pytest.mark.parametrize(
    "method,params",
    [
        ("list", {"owner": "secret"}),
        ("change", {"action": "disable", "expected_revision": True}),
        ("change", {"action": "disable", "expected_revision": 1, "item_id": "0" * 32}),
        ("change", {"action": "auto_on", "expected_revision": 1, "item_id": "0" * 32}),
        ("change", {"action": "allow_auto", "expected_revision": 1}),
        ("change", {"action": "forget", "expected_revision": "1"}),
        ("change", {"action": "forget", "expected_revision": 1}),
        ("change", {"action": "stop", "expected_revision": 1, "item_id": "secret"}),
        ("change", {"action": "choose", "expected_revision": 1, "value": "secret"}),
    ],
)
async def test_rpc_invalid_params_are_redacted(store, caplog, method, params):
    with pytest.raises(JsonRpcError) as exc:
        await build_dispatcher().dispatch(
            f"preference.{method}", params, context(store)
        )
    assert exc.value.code == RpcErrorCode.INVALID_PARAMS
    assert "secret" not in str(exc.value.to_body()) + caplog.text
    assert (await store.snapshot())["revision"] == 1


async def test_rpc_session_changed_read_blocked_write_rolled_back(store, monkeypatch):
    ctx = context(store)
    call = build_dispatcher().dispatch
    protect = store._cipher.protect

    def disconnect(data, entropy):
        ctx.connection.is_closed = True
        return protect(data, entropy)

    monkeypatch.setattr(store._cipher, "protect", disconnect)
    args = {"action": "disable", "expected_revision": 1}
    with pytest.raises(JsonRpcError) as exc:
        await call("preference.change", args, ctx)
    assert exc.value.code == INVALID_STATE and (await store.snapshot())["enabled"]
    ctx = context(store)

    async def switch():
        ctx.connection.desktop_session = "other"
        return {"items": ["secret"]}

    monkeypatch.setattr(store, "snapshot", switch)
    with pytest.raises(JsonRpcError) as exc:
        await call("preference.list", {}, ctx)
    assert exc.value.code == INVALID_STATE and "secret" not in str(exc.value)


async def test_rpc_unavailability_does_not_log_private_errors(
    store, monkeypatch, caplog
):
    async def fail():
        raise RuntimeError("secret")

    monkeypatch.setattr(store, "snapshot", fail)
    for service in (None, store):
        with pytest.raises(JsonRpcError) as exc:
            await build_dispatcher().dispatch("preference.list", {}, context(service))
        assert exc.value.code == INVALID_STATE
        assert "secret" not in str(exc.value.to_body()) + caplog.text
