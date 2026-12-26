"""Run actual Trace and Checkpoint stores without a network or user workspace."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing

import pytest

from app.harness.__main__ import analyze
from app.harness.mining import mine, propose
from app.harness.policy import Policy
from app.models.types import ToolCall
from app.trace import SQLiteTraceEventHandler
from tests.offline.verification.test_csv_sum import GOAL
from tests.offline.verification.test_runtime_verification import PUBLISH, batch
from tests.offline.verification.test_runtime_verification import env as env


async def run(
    env,
    text="合计=30",
    publish=True,
    *,
    private=False,
    policy="baseline",
    injected=False,
    group="Secret-Group",
    before=(),
    after=(),
):
    (env.ws / "sales.csv").write_bytes(b"amount\n10\n20\n")
    call = ToolCall(
        id="w",
        name="write_file",
        arguments={
            "path": "report.md",
            "content": text,
        },
    )
    runtime, _ = env.runtime(
        batch(*before, call, *((PUBLISH,) if publish else ()), *after),
        harness_policy=policy,
    )
    goal = GOAL.model_copy(update={"create": False, "publish": not private})
    result = await runtime.run(
        "ConfidentialRequest",
        delivery_requirement=goal,
        event_handler=SQLiteTraceEventHandler(env.trace),
    )
    db = env.trace.database_path
    row = await mine(db, result.run_id, group=group, injected=injected)
    assert row is not None
    return row, result.run_id


@pytest.mark.parametrize(
    "text,shape",
    [
        ("合计=0", "valid"),
        ("合计=30\n", "valid"),
        ("合计=-4", "valid"),
        ("合计=30\r\n", "invalid" if os.linesep == "\r\n" else "valid"),
        ("合计=00", "invalid"),
        ("合计=-0", "invalid"),
        ("合计=+30", "invalid"),
        ("合计=３０", "invalid"),
        ("合计=30\n\n", "invalid"),
        ("# 说明\n合计=30", "invalid"),
    ],
)
async def test_shape_by_actual_bytes(env, text, shape):
    row, _ = await run(env, text, publish=False, private=True)
    assert row.first_format == shape
    assert row.signal == (
        "format" if shape == "invalid" else "success" if row.successful else "excluded"
    )


@pytest.mark.parametrize(
    "publish,private,body,publication,signal",
    [
        (True, False, "合计=30", "confirmed", "success"),
        (False, False, "合计=30", "not_dispatched", "missed_publish"),
        (False, False, "合计=99", "not_dispatched", "excluded"),
        (False, True, "合计=30", "not_dispatched", "success"),
        (True, True, "合计=30", "no_effect", "excluded"),
        (True, False, "SecretAnswer", "no_effect", "excluded"),
    ],
)
async def test_publication_signals(env, publish, private, body, publication, signal):
    row, rid = await run(env, body, publish=publish, private=private)
    assert row.publication == publication
    assert row.signal == signal
    output = row.model_dump_json()
    for value in [rid, "sales.csv", "amount", "report.md", "Secret", "Confidential"]:
        assert value not in output


@pytest.mark.parametrize("shape,policy", [(True, Policy.LINE), (False, Policy.PUBLISH)])
async def test_proposals_require_three_roots_and_groups(env, shape, policy):
    text = "合计=30" if not shape else "合计=30\n说明"
    samples = [
        (await run(env, text, publish=False, group=key))[0]
        for key in ("A", "a", "B", "C")
    ]
    assert propose(samples[:3])["candidate"] is None
    assert propose(samples + samples)["candidate"] == policy
    same_root = samples[0].model_copy(update={"group": samples[3].group})
    assert propose([*samples[:3], same_root])["candidate"] is None
    for field, value in [
        ("injected", True),
        ("recovered", True),
        ("policy", Policy.LINE),
        ("policy", None),
    ]:
        assert (
            propose([*samples[:3], samples[-1].model_copy(update={field: value})])[
                "candidate"
            ]
            is None
        )


@pytest.mark.parametrize("state", ["rejected", "unknown"])
async def test_publication_rejection_and_unknown_are_never_missed_publish(env, state):
    _, rid = await run(env, "invalid" if state == "rejected" else "合计=30")
    db = env.trace.database_path
    with closing(sqlite3.connect(db)) as conn, conn:
        if state == "rejected":
            conn.execute(
                "DELETE FROM tool_operations WHERE tool_name = 'artifact_publish'"
            )
        else:
            conn.execute(
                """UPDATE tool_operations SET state = 'unknown', result_json = NULL
                   WHERE tool_name = 'artifact_publish'"""
            )
    row = await mine(db, rid, group="A")
    assert row.publication == state
    assert row.signal == "excluded"


@pytest.mark.parametrize("field", ["digest", "policy", "fingerprint", "truncated"])
async def test_inconsistent_evidence_abstains(env, field):
    _, rid = await run(env, publish=False)
    db = env.trace.database_path
    with closing(sqlite3.connect(db)) as conn, conn:
        if field == "digest":
            conn.execute("UPDATE tool_operations SET target_digest = 'modified'")
        elif field == "truncated":
            conn.execute("DELETE FROM agent_events WHERE type = 'tool_completed'")
        else:
            conn.execute(
                """UPDATE agent_events
                   SET payload_json = json_set(payload_json, ?, 'Secret')
                   WHERE type = 'agent_started'""",
                ("$.harness_" + field,),
            )
    row = await mine(db, rid, group="A")
    assert row.signal == "excluded" and "Secret" not in row.model_dump_json()
    if field in ("digest", "truncated"):
        assert row.first_format == "unknown"
    if field == "policy":
        assert row.policy is None


async def test_first_successful_write_is_separate_from_final_verification(env):
    early = ToolCall(
        id="first",
        name="write_file",
        arguments={"path": "report.md", "content": "标题"},
    )
    row, _ = await run(env, before=(early,), publish=False, private=True)
    assert row.first_format == "invalid" and row.csv_sum == "satisfied"
    assert row.successful and row.signal == "success"
    elsewhere = early.model_copy(
        update={"arguments": {"path": "other.md", "content": "1"}}
    )
    row, _ = await run(env, before=(elsewhere,), publish=False)
    assert row.first_format == "valid" and row.signal == "excluded"


async def test_recovery_and_missing_cost_are_diagnostics(env):
    row, rid = await run(env, publish=False)
    db = env.trace.database_path
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            """INSERT INTO run_operation_scopes(run_id, root_run_id, parent_run_id)
               VALUES ('resumed', ?, ?)""",
            (rid, rid),
        )
        conn.execute("UPDATE model_requests SET chargeable_tokens = NULL")
    recovered = await mine(db, rid, group="A")
    assert recovered.root == row.root and recovered.recovered
    assert recovered.total_tokens is None and recovered.model_calls == 2
    assert recovered.signal == "excluded"
    report = propose([row, recovered])
    assert report["roots"] == report["excluded"] == 1


async def test_explicit_development_only_read_only_and_no_raw_fields(env, tmp_path):
    db = env.trace.database_path
    _, rid = await run(env, "Secret report", publish=False)
    groups = tmp_path / "groups.json"
    entry = {"run_id": rid, "group": "Secret", "injected": True}
    groups.write_text(json.dumps([entry, entry, dict(entry, run_id="missing")]))
    original = db.read_bytes()
    result = await analyze(db, groups)
    assert db.read_bytes() == original
    assert result["requested"] == 3 and result["unavailable"] == 1
    assert len(result["samples"]) == 1
    sample = result["samples"][0]
    assert sample["injected"] and sample["signal"] == "excluded"
    assert sample["first_format"] == "invalid" and sample["model_calls"] == 2
    assert "Secret" not in json.dumps(result) and rid not in json.dumps(result)
    missing = tmp_path / "missing.db"
    assert await mine(missing, rid, group="A") is None and not missing.exists()
    groups.write_text(json.dumps([dict(entry, injected="false")]))
    with pytest.raises(ValueError):
        await analyze(db, groups)
