import json

import pytest

from app.harness.rsi.verification import propose_verified
from app.harness.rsi.verification.tool import ReplayResult, VerifyCandidate
from app.models.types import ToolCall
from tests.eval.rsi_blind_data import BLOCKS, H1_ID, dev_tasks
from tests.eval.rsi_feedback_search import BoundReplay
from tests.eval.rsi_trial import MODEL, provider
from tests.offline.harness.test_rsi_optimizer import (
    H0,
    H1,
    PARENT,
    FakeModelAdapter,
    observation,
    reply,
)


def edit(value, obs="dev-07"):
    return dict(
        parameter="context_lines",
        value=value,
        evidence=[obs],
        reason="eviction",
        prediction="recover",
        risk="input",
    )


async def replay(row, policy):
    ok = policy.context_lines >= row.distance and row.count <= policy.max_matches
    return ReplayResult(
        group=row.group,
        parent=row.parent,
        root=row.root,
        policy=policy,
        visible=ok,
        correct=True,
        direct=ok,
        blocked=False,
    )


def session(**opt):
    return VerifyCandidate(
        [observation(7, distance=2)], parent_id=PARENT, target=H1, replay=replay, **opt
    )


async def test_native_replay_uses_candidate_not_nested_runtime_defaults(tmp_path):
    block = BLOCKS[0]
    rows = [
        observation(
            i,
            parent=H1_ID,
            group=c.case_id,
            count=c.count,
            distance=c.match.count("\n"),
            visible="\n" not in c.match,
            rereads=int("\n" in c.match),
        )
        for i, c in enumerate(dev_tasks(block))
    ]
    directory = {b: (rows if b == block else []) for b in BLOCKS}
    calls = [
        reply(
            call=ToolCall(
                id=f"test{i}",
                name="verify_candidate",
                arguments=edit(i, obs=rows[7].group),
            )
        )
        for i in (1, 2)
    ]
    for live in (True, False):
        check = BoundReplay(tmp_path, directory, live)
        adapter = FakeModelAdapter(
            provider(False), calls + [reply(content='{"keep":[2]}')]
        )
        result = await propose_verified(
            adapter,
            provider="deepseek",
            model=MODEL,
            rows=rows,
            parent_id=H1_ID,
            target=H1,
            proposer=H1,
            prior=[H0],
            replay=check,
        )
        assert result["offered"] == [{"max_matches": 6, "context_lines": 2}]
        assert len(check.checked) == 2
        assert [a["status"] for a in result["attempts"]] == ["failed", "pass"]


@pytest.mark.parametrize("feedback", [True, False])
@pytest.mark.parametrize("proposer", [H0, H1])
async def test_failure_and_revision_in_projected_agent(feedback, proposer):
    calls = [
        reply(call=ToolCall(id=f"trial{i}", name="verify_candidate", arguments=edit(i)))
        for i in (1, 2)
    ]
    adapter = FakeModelAdapter(
        provider(False), calls + [reply(content='{"keep":[1,2]}')]
    )
    r = await propose_verified(
        adapter,
        provider="deepseek",
        model=MODEL,
        rows=[observation(i, distance=2) for i in range(24)],
        parent_id=PARENT,
        target=H1,
        proposer=proposer,
        prior=[H0],
        replay=replay,
        feedback=feedback,
    )
    assert r["offered"] == [dict(max_matches=6, context_lines=2)]
    assert [a["status"] for a in r["attempts"]] == ["failed", "pass"]
    assert len(adapter.requests) == 3 and r["tools"] == 2
    assert len(r["visible"][0]) == (24 if proposer == H1 else 18)
    req = adapter.requests[1]
    note = next(m.content for m in req.messages if m.name == "verify_candidate")
    assert ("still_missing" in note) == feedback
    assert ("recorded" in note) != feedback
    assert "dev-08" not in note
    assert all("可行动作表" not in (m.content or "") for m in req.messages)


async def test_unknown_unseen_and_unverified_rejected():
    s = session()
    s.allowed_on_turn = True
    assert "invalid_or_unseen" in await s.execute(edit(1))
    with pytest.raises(ValueError):
        await s.execute(edit(1))
    assert s.select('{"keep":[1]}') == []
    for malformed in (
        '{"keep":[2]}',
        '{"keep":[1,1]}',
        '{"keep":[true]}',
        '{"keep":[1],"keep":[]}',
        '{"keep":[],"value":2}',
    ):
        with pytest.raises(ValueError):
            s.select(malformed)
    s.seen.add("dev-07")
    s.allowed_on_turn = True
    assert "invalid_or_unseen" in await s.execute(edit(3))
    s.allowed_on_turn = True
    with pytest.raises(ValueError):
        await s.execute(edit(2))


async def test_wrong_parent_stops_replay():
    s = session()
    s.seen.add("dev-07")
    s.allowed_on_turn = True

    async def wrong(r, p):
        return (await replay(r, p)).model_copy(update={"parent": "other"})

    s.replay = wrong
    with pytest.raises(ValueError):
        await s.execute(edit(2))
    with pytest.raises(ValueError):
        s.select('{"keep":[]}')


async def test_partial_success_needs_actual_recovery_and_new_move():
    s = VerifyCandidate(
        [observation(7, distance=2), observation(9)],
        parent_id=PARENT,
        target=H1,
        replay=replay,
    )
    s.seen.update(s.rows)
    s.allowed_on_turn = True
    response = await s.execute(edit(1) | {"evidence": ["dev-07", "dev-09"]})
    assert json.loads(response)["status"] == "partial"
    s.allowed_on_turn = True
    assert "repeat_or_rejected" in await s.execute(edit(1))
    assert s.select('{"keep":[2]}') == []
    assert s.select('{"keep":[1]}') == [dict(max_matches=6, context_lines=1)]
