"""P2 fact ownership, exclusion lifetime and rollback checks, no model calls."""

import asyncio
import json
import sqlite3

import pytest

from app.memory.preferences import store as storage
from app.memory.preferences.store import PreferenceConflict, PreferenceError
from app.server.rpc import build_dispatcher
from tests.offline.memory.test_preference_store import context, record, sole
from tests.offline.memory.test_v5_store import (
    change,
    ledger,  # noqa: F401
    reopen,
)

SITUATION = dict(
    audience="self",
    purpose="purpose-secret",
    object="object-secret",
    conditions=["condition-secret"],
)


async def restrict(store, **overrides):
    current = await store.snapshot()
    row = current["items"][0]
    params = dict(
        expected_revision=current["revision"],
        conversation_id="context-secret",
        input_id="correction-secret",
        item_id=row["id"],
        item_revision=row["revision"],
        terms=["boundary-secret", "alternate-secret"],
    )
    return await store.exclude_context(**(params | overrides))


def document(store):
    with sqlite3.connect(store.database) as db:
        owner, blob = db.execute(
            "SELECT owner, encrypted FROM preference_state"
        ).fetchone()
    assert b"-secret" not in store.database.read_bytes()
    return json.loads(store._cipher.unprotect(blob, owner))


async def activate(store):
    await record(store, 1, "correct", situation=SITUATION)
    return sole(await record(store, 2, "correct", situation=SITUATION))


async def test_current_support_only_and_legacy_evidence_placeholders(ledger):  # noqa: F811
    assert "situations" not in sole(await record(ledger, 0))
    other = SITUATION | {"purpose": "not-current"}
    await record(ledger, 1, situation=other)
    await record(ledger, 2)
    await record(ledger, 3, value="blue", situation=other)
    await record(ledger, 4, situation=SITUATION)
    row = sole(await record(ledger, 5, situation=SITUATION))
    assert row["situations"] == [{}, SITUATION, SITUATION]
    assert row["support"] == 3 and row["state"] == "active"
    row["situations"][-1]["conditions"].clear()
    assert sole(await ledger.snapshot())["situations"][-1] == SITUATION
    revision = sole(
        await record(
            ledger,
            6,
            "correct",
            "blue",
            task_id="task-5",
            situation=SITUATION | {"object": "changed"},
        )
    )
    assert revision["situations"] == [SITUATION | {"object": "changed"}]
    assert revision["support"] == 1
    assert "not-current" not in json.dumps(document(ledger))


async def test_exclusion_private_no_vote_or_time_refresh(ledger):  # noqa: F811
    now = 10.0
    ledger._clock = lambda: now
    item = await activate(ledger)
    now += 30
    result = await restrict(ledger)
    assert result.committed
    row = sole(result)
    assert row == item | {
        "revision": item["revision"] + 1,
        "exclusions": [["boundary-secret", "alternate-secret"]],
    }
    assert "context-secret" not in json.dumps(row)
    assert "correction-secret" not in json.dumps(row)
    doc = document(ledger)
    protected = doc["items"][row["id"]]
    assert protected["events"][-1]["evidence"]["situation"] == SITUATION
    assert protected["exclusions"][0]["conversation"] == "context-secret"
    public = await build_dispatcher().dispatch("preference.list", {}, context(ledger))
    assert "-secret" not in json.dumps(public)
    assert "exclusions" not in sole(public) and "situations" not in sole(public)
    now = 10.0 + storage._WINDOW
    assert not (await ledger.snapshot())["items"]
    assert "-secret" not in json.dumps(document(ledger))


@pytest.mark.parametrize(
    "edit",
    [
        {"audience": "other"},
        {"audience": None},
        {"purpose": []},
        {"purpose": " "},
        {"object": "a" * 41},
        {"conditions": [""]},
        {"conditions": [3]},
        {"conditions": ["a"] * 5},
        {"conditions": "x"},
        {"prompt": "raw"},
    ],
)
async def test_only_bounded_situation_facts(ledger, edit):  # noqa: F811
    with pytest.raises(PreferenceError):
        await record(ledger, 1, situation=SITUATION | edit)
    assert not await ledger.has_input("input-1")


@pytest.mark.parametrize("kind", ["forget", "stop", "reject"])
async def test_no_control_can_carry_a_situation(ledger, kind):  # noqa: F811
    with pytest.raises(PreferenceError):
        await record(ledger, 1, kind, situation=SITUATION)
    assert not await ledger.has_input("input-1")


@pytest.mark.parametrize(
    "terms",
    [
        [],
        ["\t"],
        ["a\n"],
        ["b" * 41],
        ["a"] * 5,
        [False],
        ["1", None],
        "x",
    ],
)
async def test_only_bounded_exclusion_terms(ledger, terms):  # noqa: F811
    before = await activate(ledger)
    with pytest.raises(PreferenceError):
        await restrict(ledger, terms=terms)
    assert not await ledger.has_input("correction-secret")
    assert sole(await ledger.snapshot()) == before


@pytest.mark.parametrize("expire", [True, False])
async def test_exclusion_withdrawal_suspends_only_affected_item(ledger, expire):  # noqa: F811
    now = 10.0
    ledger._clock = lambda: now
    item = sole(await record(ledger, 1, "declare", situation=SITUATION))
    result = await restrict(ledger)
    now += 20
    before = await record(ledger, 2, "declare", field="another", situation=SITUATION)
    assert before["items"][0] == sole(result)
    if expire:
        now = 10.0 + storage._WINDOW
    else:
        await ledger.delete_conversation("context-secret")
    after, unrelated = (await ledger.snapshot())["items"]
    assert unrelated == before["items"][1]
    assert "exclusions" not in after and after["state"] == "paused"
    assert (after["value"], after["support"]) == (item["value"], 1)
    assert "boundary-secret" not in json.dumps(document(ledger))
    updated = await record(ledger, 3, "declare", situation=SITUATION)
    assert updated["items"][0]["state"] == "active"


async def test_independent_exclusions_do_not_collapse_on_source_removal(ledger):  # noqa: F811
    await activate(ledger)
    first = await restrict(ledger)
    again = await restrict(ledger, input_id="another")
    assert not again.committed and again == first
    assert await ledger.has_input("another")
    second = await restrict(ledger, input_id="next", conversation_id="independent")
    assert second.committed and sole(second)["exclusions"] == sole(first)["exclusions"]
    await ledger.delete_conversation("context-secret")
    row = sole(await ledger.snapshot())
    assert row["state"] == "active" and row["exclusions"] == sole(first)["exclusions"]
    assert "context-secret" not in json.dumps(document(ledger))
    await ledger.delete_conversation("independent")
    assert sole(await ledger.snapshot())["state"] == "paused"


@pytest.mark.parametrize("variant", [True, False])
async def test_only_a_changed_constraint_set_needs_review(ledger, variant):  # noqa: F811
    other = SITUATION | {"conditions": ["removed-secret"]} if variant else SITUATION
    await record(ledger, 1, situation=other)
    for i in (2, 3, 4):
        await record(ledger, i, situation=SITUATION)
    assert sole(await ledger.snapshot())["state"] == "active"
    await ledger.delete_conversation("session-1")
    row = sole(await ledger.snapshot())
    assert row["state"] == ("paused" if variant else "active")
    assert row["support"] == 3 and row["situations"] == [SITUATION] * 3
    assert "removed-secret" not in json.dumps(document(ledger))
    assert sole(await record(ledger, 5, situation=SITUATION))["state"] == "active"


async def test_fifth_vote_reentering_cannot_broaden_allowed_context(ledger):  # noqa: F811
    await record(ledger, 0)
    for i in range(1, 5):
        await record(ledger, i, situation=SITUATION)
    assert sole(await ledger.snapshot())["state"] == "active"
    await ledger.delete_conversation("session-3")
    row = sole(await ledger.snapshot())
    assert row["support"] == 4 and row["situations"][0] == {}
    assert row["state"] == "paused" and not row["strategies"]


@pytest.mark.parametrize("action", ["forget", "stop"])
async def test_explicit_controls_erase_scope_and_exceptions(ledger, action):  # noqa: F811
    item = await activate(ledger)
    await restrict(ledger)
    replaced = sole(
        await record(
            ledger,
            3,
            "declare",
            "blue",
            situation=dict(audience="self", object="", purpose="", conditions=[]),
        )
    )
    assert replaced["source"] == "declared" and replaced["value"] == "blue"
    assert "boundary-secret" in json.dumps(replaced)
    assert "purpose-secret" not in json.dumps(document(ledger))
    after = await change(ledger, action, item["id"])
    if action == "stop":
        assert sole(after)["state"] == "disabled"
        assert not (await restrict(ledger, input_id="later")).committed
    else:
        assert not after["items"]
    assert "-secret" not in json.dumps(document(ledger))


async def test_manual_pause_survives_exclusion_withdrawal_and_rollback(ledger):  # noqa: F811
    item = await activate(ledger)
    await restrict(ledger)
    old = await reopen(ledger, v5=False)
    rolled = sole(await old.snapshot())
    assert rolled["state"] == "paused" and not rolled["strategies"]
    assert "-secret" not in json.dumps(rolled)
    assert sole(await record(old, 7, "correct")) == rolled
    with pytest.raises(PreferenceError):
        await restrict(old)
    with pytest.raises(PreferenceError):
        await record(old, 4, situation=SITUATION)
    assert sole(await ledger.snapshot())["state"] == "active"
    await change(old, "pause_auto", item["id"])
    await record(ledger, 5, "declare", situation=SITUATION)
    await old.delete_conversation("context-secret")
    row = sole(await change(ledger, "allow_auto", item["id"]))
    assert row["state"] == "paused" and "exclusions" not in row


async def test_retry_conflict_and_input_fences_across_operations(ledger):  # noqa: F811
    await record(ledger, 1, "correct", situation=SITUATION)
    assert not (await restrict(ledger)).committed
    await record(ledger, 2, "correct", situation=SITUATION)
    with pytest.raises(PreferenceConflict):
        await restrict(ledger, expected_revision=1)
    with pytest.raises(PreferenceConflict):
        await restrict(ledger, item_revision=1)
    with pytest.raises(PreferenceError):
        await restrict(ledger, still_connected=lambda: False)
    assert not await ledger.has_input("correction-secret")
    first = await restrict(ledger)
    assert first.committed
    other = await reopen(ledger)
    duplicate = await restrict(other, expected_revision=0, item_revision=0)
    assert first == duplicate and not duplicate.committed
    assert not (await record(other, 8, input_id="correction-secret")).committed
    assert not (await restrict(ledger, input_id="input-1")).committed


async def test_delete_exclusion_race_cannot_resurrect_terms(ledger):  # noqa: F811
    await activate(ledger)
    other = await reopen(ledger)
    await asyncio.gather(
        ledger.delete_conversation("context-secret"),
        restrict(other),
    )
    assert not (await restrict(ledger, input_id="fresh")).committed
    assert "exclusions" not in sole(await other.snapshot())
    assert "context-secret" not in json.dumps(document(ledger))
