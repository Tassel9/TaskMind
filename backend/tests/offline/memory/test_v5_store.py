"""V5 withdrawal, durable delivery idempotency and decision identity."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from itertools import product
from pathlib import Path

import pytest

from app.memory.preferences import store as storage
from app.memory.preferences.store import (
    PreferenceConflict,
    PreferenceError,
    PreferenceStore,
    _apply,
    _prune,
    _view,
)
from tests.offline.memory.test_preference_store import TokenCipher, record, sole


@pytest.fixture
async def ledger(tmp_path):
    store = PreferenceStore(
        tmp_path / "local.db", tmp_path, cipher=TokenCipher(), v5=True
    )
    await store.initialize()
    await store.change("enable", 0)
    return store


async def reopen(store, *, v5=True):
    result = PreferenceStore(
        store.database, store.workspace, cipher=store._cipher, clock=store._clock, v5=v5
    )
    await result.initialize()
    return result


async def change(store, action, item_id=None):
    return await store.change(action, (await store.snapshot())["revision"], item_id)


async def sequence(store, seq, *, grouped=False):
    for i, token in enumerate(seq):
        await record(
            store,
            i,
            "correct" if token.isupper() else "choose",
            token.upper(),
            conversation_id="remove" if grouped and token == "b" else f"session-{i}",
        )


def allowed(row):
    if (
        row["state"] == "active"
        and not row["auto_paused"]
        and "L2b" in row["strategies"]
    ):
        return row["value"]
    return None


@pytest.mark.parametrize("auto", [True, False])
async def test_c01_no_upgrade_even_after_restart_control_changes_or_replay(
    ledger, auto
):
    if auto:
        await change(ledger, "auto_on")
    await sequence(ledger, "AbA")
    assert sole(await ledger.snapshot())["state"] == "observing"
    await ledger.delete_conversation("session-1")
    after = await ledger.snapshot()
    item = sole(after)
    assert item["state"] == "paused" and not item["strategies"]
    assert item["support"] == 2
    old = await reopen(ledger, v5=False)
    assert after == await old.snapshot()
    await change(old, "disable")
    await change(old, "enable")
    await change(old, "auto_on")
    await change(old, "pause_auto", item["id"])
    await change(old, "allow_auto", item["id"])
    await record(old, 90, "correct", "A", field="other")
    assert (await old.snapshot())["items"][0]["state"] == "paused"
    await record(old, 91, "correct", "A", task_id="task-2")
    # Replacing an existing vote with a different kind cannot lift review.
    await record(ledger, 92, "choose", "A", task_id="task-2")
    await record(ledger, 93, "correct", "A", task_id="task-2")
    assert not (await ledger.snapshot())["items"][0]["strategies"]
    assert allowed((await record(ledger, 94, "correct", "A"))["items"][0]) == "A"


@pytest.mark.parametrize("grouped", [True, False])
async def test_c02_no_direction_switch_with_single_or_many_sources(ledger, grouped):
    await sequence(ledger, "aaabbb", grouped=grouped)
    assert allowed(sole(await ledger.snapshot())) == "B"
    for cid in ["remove"] if grouped else ["session-5", "session-4", "session-3"]:
        await ledger.delete_conversation(cid)
        assert not allowed(sole(await ledger.snapshot()))
    row = sole(await ledger.snapshot())
    assert (row["value"], row["support"], row["state"]) == ("A", 3, "paused")
    assert sole(await record(ledger, 8, "declare", "A"))["state"] == "active"


@pytest.mark.parametrize("expire", [True, False])
async def test_same_direction_stays_active_when_four_votes_become_three(ledger, expire):
    now = 100.0
    ledger._clock = lambda: now
    await record(ledger, 1)
    now += 1
    for i in range(2, 5):
        await record(ledger, i)
    if expire:
        now += storage._WINDOW - 1
    else:
        await ledger.delete_conversation("session-1")
    item = sole(await ledger.snapshot())
    assert item["support"] == 3 and allowed(item) == "orange"


async def test_out_of_order_expiry_cannot_recombine_corrections(ledger):
    # A clock correction can put the middle timestamp outside the survival window.
    now = 100.0
    ledger._clock = lambda: now
    await record(ledger, 1, "correct")
    now = 80.0
    await record(ledger, 2, "choose", "other")
    now = 120.0
    await record(ledger, 3, "correct")
    now = storage._WINDOW + 81.0
    old = await reopen(ledger, v5=False)
    assert sole(await old.snapshot())["state"] == "paused"
    assert not sole(await ledger.snapshot())["strategies"]


def test_withdrawal_never_creates_permission_exhaustive():
    """All two-to-six decision histories and all nontrivial source subsets."""
    examined = retained = 0
    for n in range(2, 7):
        for seq in product("aAbB", repeat=n):
            item = dict(
                id="x", scope="s", field="f", revision=0, updated_at=0, events=[]
            )
            for i, token in enumerate(seq):
                _apply(
                    item,
                    dict(
                        task=i,
                        conversation=i,
                        at=i,
                        value=token.upper(),
                        kind="correct" if token.isupper() else "choose",
                    ),
                    independent=True,
                )
            before = allowed(_view(item))
            for mask in range(1, 2**n - 1):
                events = [
                    dict(e, conversation=bool(mask & (1 << e["task"])))
                    for e in item["events"]
                ]
                doc = dict(items={"x": dict(item, events=events)}, revision=0)
                _prune(doc, 10, True, v5=True)
                if doc["items"]:
                    after = allowed(_view(doc["items"]["x"]))
                    assert not after or before == after, (seq, mask)
                    retained += bool(after)
                examined += 1
    assert (examined, retained) == (288_672, 50_014)


async def test_c05_restart_pause_learn_forget_stop_resume(ledger):
    await change(ledger, "auto_on")
    await sequence(ledger, "AA")
    first = sole(await ledger.snapshot())["id"]
    await change(ledger, "pause_auto", first)
    other = await reopen(ledger)
    item = sole(await record(other, 2, value="A"))
    assert item["auto_paused"] and item["support"] == 3 and not allowed(item)
    assert allowed(sole(await change(other, "allow_auto", first))) == "A"
    await change(other, "forget", first)
    second = sole(await record(ledger, 3))
    assert second["support"] == 1 and second["id"] != first
    await change(ledger, "stop", second["id"])
    blocked = await record(other, 4, "declare")
    assert not blocked.committed and sole(blocked)["state"] == "disabled"
    assert not sole(blocked)["value"]
    await change(other, "resume", second["id"])
    assert not (await record(ledger, 4, "declare"))["items"]
    third = sole(await record(ledger, 5))
    assert third["id"] not in {first, second["id"]} and third["support"] == 1


async def test_verified_alias_link_follows_source_except_explicit_stop(ledger):
    alias = {"scope": "alt", "field": "synonym"}
    await record(ledger, 0)
    item = sole(await record(ledger, 1, alias=alias))
    assert item["aliases"] == [alias]
    await ledger.delete_conversation("session-1")
    assert "aliases" not in sole(await ledger.snapshot())
    await record(ledger, 2, alias=alias)
    rebound = sole(await record(ledger, 3, **alias))
    assert rebound["id"] == item["id"] and rebound["support"] == 3
    await change(ledger, "stop", item["id"])
    await ledger.delete_conversation("session-2")
    old = await reopen(ledger, v5=False)
    after = sole(await record(old, 4, "declare", **alias))
    assert after["state"] == "disabled" and after["aliases"] == [alias]
    assert not after["support"] and not after["value"]


async def test_c05_declaring_while_paused_preserves_user_control(ledger):
    await sequence(ledger, "AA")
    key = sole(await ledger.snapshot())["id"]
    await change(ledger, "pause_auto", key)
    declared = sole(await record(ledger, 2, "declare", "B"))
    assert declared["value"] == "B" and declared["source"] == "declared"
    assert declared["auto_paused"] and declared["state"] == "paused"
    old = await reopen(ledger, v5=False)
    assert sole(await old.snapshot()) == declared
    restored = sole(await change(old, "allow_auto", key))
    assert not restored["auto_paused"] and restored["state"] == "active"


async def test_no_op_against_declaration_seals_input_but_never_reports_a_vote(ledger):
    original = await record(ledger, 0, "declare")
    for i, kind in enumerate(("choose", "correct"), start=1):
        unchanged = await record(ledger, i, kind)
        assert not unchanged.committed and unchanged == original
        assert await ledger.has_input(f"input-{i}")
    conflict = await record(ledger, 3, "correct", "other")
    assert conflict.committed and sole(conflict)["state"] == "paused"
    repeated = await record(ledger, 4, "correct", "other")
    assert not repeated.committed and repeated == conflict


@pytest.mark.parametrize(
    ("broad", "narrow", "withdrawal"),
    [
        ("correct", "correct", "partial"),
        ("correct", "declare", "all"),
        ("declare", "declare", "forget"),
        ("declare", "correct", "all"),
        ("correct", "correct", "command"),
        ("correct", "correct", "stop"),
        ("correct", "correct", "expiry"),
    ],
)
async def test_c06_lost_exception_suspends_broader_rule(
    ledger, broad, narrow, withdrawal
):
    now = 100.0
    ledger._clock = lambda: now
    child = dict(scope="个人阅读投影", field="显示主题")
    parent = dict(scope="个人阅读", field="显示主题")
    await record(ledger, 0, narrow, "浅色", **child)
    if narrow == "correct":
        await record(
            ledger,
            1,
            narrow,
            "浅色",
            **child,
            conversation_id="session-1" if withdrawal == "partial" else "session-0",
        )
    now += 60
    await record(ledger, 2, broad, "深色", **parent)
    if broad == "correct":
        await record(ledger, 3, broad, "深色", **parent)
    before = await ledger.snapshot()
    sub, base = before["items"]
    assert sub["state"] == base["state"] == "active"
    if withdrawal in ("forget", "stop"):
        await change(ledger, withdrawal, sub["id"])
    elif withdrawal == "command":
        await record(ledger, 4, "forget", "", **child)
    elif withdrawal == "expiry":
        now += storage._WINDOW - 60
    else:
        await ledger.delete_conversation("session-0")
    old = await reopen(ledger, v5=False)
    rows = (await change(old, "auto_on"))["items"]
    row = next(r for r in rows if r["id"] == base["id"])
    assert row["state"] == "paused" and not row["strategies"]
    assert row["value"] == base["value"] and row["revision"] > base["revision"]
    assert row["support"] == base["support"]
    if withdrawal == "partial":
        assert rows[0]["state"] == "observing"
    elif withdrawal != "stop":
        assert len(rows) == 1
        with sqlite3.connect(ledger.database) as db:
            owner, blob = db.execute(
                "SELECT owner, encrypted FROM preference_state"
            ).fetchone()
        raw = ledger._cipher.unprotect(blob, owner).decode()
        assert not any(t in raw for t in ("浅色", "投影", sub["id"], "session-0"))
    confirmed = await record(ledger, 5, broad, "深色", **parent)
    assert (
        next(r for r in confirmed["items"] if r["id"] == base["id"])["state"]
        == "active"
    )


async def test_c06_confirmed_name_and_inserted_qualifier_respect_manual_pause(ledger):
    await sequence(ledger, "AA")
    base = sole(await ledger.snapshot())
    await change(ledger, "pause_auto", base["id"])
    await record(
        ledger,
        2,
        "declare",
        "B",
        scope="separate wording",
        field="other",
        alias={"scope": "synthetic narrow scope", "field": "synthetic-field"},
    )
    await ledger.delete_conversation("session-2")
    row = sole(await ledger.snapshot())
    assert row["state"] == "paused" and row["auto_paused"]
    assert not sole(await change(ledger, "allow_auto", base["id"]))["strategies"]
    assert allowed(sole(await record(ledger, 3, "correct", "A"))) == "A"


@pytest.mark.parametrize(
    ("scope", "field", "value", "votes"),
    [
        ("个人写作", "主题", "浅", 1),
        ("个人阅读投影", "字体", "浅", 1),
        ("个人阅读投影", "主题", "深", 1),
        ("个人阅读投影", "主题", "浅", 4),
    ],
)
async def test_c06_unrelated_or_still_supported_exception_keeps_parent(
    ledger, scope, field, value, votes
):
    base = sole(
        await record(ledger, 0, "declare", "深", scope="个人阅读", field="主题")
    )
    for i in range(1, votes + 1):
        await record(
            ledger,
            i,
            "declare" if votes == 1 else "choose",
            value,
            scope=scope,
            field=field,
        )
    await ledger.delete_conversation("session-1")
    assert (await ledger.snapshot())["items"][0] == base


async def test_d06_input_id_is_global_even_after_race_reanalysis_or_forget(ledger):
    other = await reopen(ledger)
    a, b = await asyncio.gather(
        record(ledger, 1, expected_revision=1),
        record(other, 1, "declare", expected_revision=1, scope="x", field="f"),
    )
    assert a == b and a.committed != b.committed
    assert "committed" not in a and await other.has_input("input-1")
    forgotten = await change(other, "forget", sole(a)["id"])
    assert await record(ledger, 1, field="z", task_id="different") == forgotten
    old = await reopen(ledger, v5=False)
    assert await record(old, 1, field="y") == forgotten


async def test_d06_receipts_and_tombstones_outlive_legacy_cache(ledger, monkeypatch):
    monkeypatch.setattr(storage, "_MAX_RECEIPTS", 2)
    for i in range(4):
        await record(ledger, i)
        await ledger.delete_conversation(f"session-{i}")
    other = await reopen(ledger)
    assert await other.has_input("input-0")
    assert not (await record(other, 0, conversation_id="new", field="x")).committed
    assert not (await record(other, 5, conversation_id="session-0")).committed
    assert not (await record(other, 6, task_id="task-0")).committed
    assert not (await other.snapshot())["items"]


async def test_d06_rollback_does_not_poison_retry_and_delete_wins(ledger):
    with pytest.raises(PreferenceError):
        await record(ledger, 1, still_connected=lambda: False)
    assert not await ledger.has_input("input-1")
    with pytest.raises(PreferenceConflict):
        await record(ledger, 1, expected_revision=0)
    assert (await record(ledger, 1)).committed
    other = await reopen(ledger)
    await asyncio.gather(
        ledger.delete_conversation("session-2"),
        record(other, 2, expected_revision=2),
    )
    assert not (await record(ledger, 3, conversation_id="session-2")).committed
    assert sole(await other.snapshot())["support"] == 1


async def test_decision_objects_revisions_and_separate_lineage_encryption(ledger):
    evidence = dict(
        parent="result-secret", origin="independent", attempt=1, object_id="x"
    )
    first = await record(ledger, 1, evidence=evidence)
    second = await record(ledger, 2, task_id="task-1", evidence=evidence)
    assert (
        second == first and not second.committed and await ledger.has_input("input-2")
    )
    edited = await record(
        ledger, 3, "correct", "blue", task_id="task-1", evidence=evidence
    )
    assert sole(edited)["support"] == 1 and sole(edited)["value"] == "blue"
    another = await record(
        ledger,
        4,
        "correct",
        "blue",
        task_id="task-1",
        evidence=evidence | {"object_id": "y"},
    )
    assert sole(another)["support"] == 2
    assert "result-secret" not in json.dumps(another)
    with sqlite3.connect(ledger.database) as db:
        owner, encrypted = db.execute(
            "SELECT owner, encrypted FROM preference_state"
        ).fetchone()
    assert b"result-secret" not in ledger.database.read_bytes()
    doc = json.loads(ledger._cipher.unprotect(encrypted, owner))
    assert doc["items"][sole(first)["id"]]["events"][0]["evidence"] == evidence
    blob = ledger.seal_lineage(evidence)
    assert ledger.open_lineage(blob) == evidence
    with pytest.raises(PreferenceError):
        ledger.open_lineage(encrypted)
    with pytest.raises(PreferenceError):
        await record(ledger, 5, evidence={"chat": "forbidden"})
    assert not await ledger.has_input("input-5")


@pytest.mark.parametrize(
    "choice",
    [
        {"spans": [[1, 5], [3, 9]], "selected": 2},
        {"spans": [[0, 1], [2, 3]], "selected": 0},
        {"spans": [[0, 1], [2, 3]], "selected": True},
        {"spans": [[0, 1], [2, 3]], "selected": 2, "text": "not allowed"},
    ],
)
async def test_malformed_choice_references_cannot_be_stored(ledger, choice):
    with pytest.raises(PreferenceError):
        await record(
            ledger,
            1,
            evidence=dict(parent="previous", origin="independent", choice=choice),
        )
    assert not await ledger.has_input("input-1")


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
async def test_c01_dpapi_process_restart_with_default_algorithm(tmp_path):
    store = PreferenceStore(tmp_path / "app.db", tmp_path, v5=True)
    await store.initialize()
    await store.change("enable", 0)
    await sequence(store, "AbA")
    await store.delete_conversation("session-1")
    script = """
import asyncio, sys
from pathlib import Path
from app.memory.preferences.store import PreferenceStore
async def main():
    root = Path(sys.argv[1])
    old = PreferenceStore(root / 'app.db', root)
    await old.initialize()
    current = await old.snapshot()
    assert not old.v5 and current['items'][0]['state'] == 'paused'
    assert not current['items'][0]['strategies'] and await old.has_input('input-1')
asyncio.run(main())
"""
    subprocess.run(
        [sys.executable, "-B", "-c", script, str(tmp_path)],
        check=True,
        cwd=Path(__file__).resolve().parents[3],
        timeout=40,
    )
