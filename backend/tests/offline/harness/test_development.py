"""First-write votes must not turn blocked actions into retry examples."""

import sqlite3
from contextlib import closing

import pytest

from app.harness.development import observe, recommend
from app.harness.mining import propose
from app.harness.policy import Policy
from app.models.types import ToolCall
from tests.offline.harness.test_mining import run
from tests.offline.verification.test_runtime_verification import env as env


async def test_first_write_survives_correction_without_reclassifying_publication(env):
    fix = ToolCall(
        id="fix",
        name="write_file",
        arguments={"path": "report.md", "content": "合计=30"},
    )
    observations = []
    for i in range(3):
        _, rid = await run(env, "标题\n合计=30", after=(fix,) if i else ())
        row = await observe(env.trace.database_path, rid, group=str(i))
        assert row and row.first_write_issue
        assert row.signal == "excluded" and row.publication == "no_effect"
        assert row.csv_sum == ("satisfied" if i else "unsatisfied")
        assert (
            "chargeable_tokens" in row.export() and "total_tokens" not in row.export()
        )
        observations.append(row)
    assert propose(observations)["candidate"] is None
    assert recommend(observations[:2] * 2)["candidate"] is None
    result = recommend(observations)
    assert result["candidate"] == Policy.LINE
    assert result["groups"]["missed_publish"] == 0
    assert result["first_write"]["additional_groups"] == 3
    injected = await observe(env.trace.database_path, rid, group="2", injected=True)
    assert not injected.first_write_issue
    assert recommend([*observations, injected])["candidate"] is None


@pytest.mark.parametrize(
    "scenario",
    [
        "unknown",
        "version",
        "receipt",
        "approval",
        "digest",
        "other",
        "repeated",
        "policy",
        "private",
        "number",
    ],
)
async def test_unverified_or_different_failure_never_votes(env, scenario):
    extra = {
        "other": ToolCall(
            id="bad",
            name="write_file",
            arguments={"path": "other.md", "content": "secret"},
        ),
        "repeated": ToolCall(
            id="again", name="artifact_publish", arguments={"path": "report.md"}
        ),
    }
    _, rid = await run(
        env,
        "合计=99" if scenario == "number" else "标题\n合计=30",
        private=scenario == "private",
        policy=Policy.LINE if scenario == "policy" else Policy.BASELINE,
        after=(extra[scenario],) if scenario in extra else (),
    )
    db = env.trace.database_path
    updates = {
        "unknown": "UPDATE tool_operations SET state='unknown' "
        "WHERE tool_name='artifact_publish'",
        "version": "UPDATE tool_operations SET target_version='bad' "
        "WHERE tool_name='artifact_publish'",
        "receipt": "INSERT INTO artifacts(id,kind,run_id,created_at) "
        "SELECT 'bad','file',run_id,'x' FROM tool_operations LIMIT 1",
        "approval": "UPDATE agent_events "
        "SET payload_json=json_set(payload_json,'$.approval_decision','denied') "
        "WHERE type='tool_completed'",
        "digest": "UPDATE tool_operations SET target_digest='corrupt' "
        "WHERE tool_name='write_file'",
    }
    if scenario in updates:
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(updates[scenario])
    row = await observe(db, rid, group="x")
    assert row and not row.first_write_issue
    assert recommend([row])["first_write"]["total_format_groups"] == 0
