import json

import pytest

from app.harness.rsi.launch import Launch, first_action, pilot, potential, verified
from app.harness.rsi.projection import Retention
from app.harness.rsi.verification.tool import VerifyCandidate
from app.models.types import Message, ToolCall
from tests.eval.rsi_local import (
    MODEL,
    local_config,
    local_estimator,
    local_registry,
    payload,
)
from tests.offline.harness.test_rsi_optimizer import (
    H0,
    H1,
    PARENT,
    FakeModelAdapter,
    observation,
    reply,
)
from tests.offline.harness.test_rsi_verification import edit, replay


def call(i, name, **kw):
    return reply(call=ToolCall(id=f"c{i}", name=name, arguments=kw))


def done():
    return reply(content='{"keep":[]}')


def records(gaps):
    return [
        observation(
            i,
            distance=2 if i in gaps else 0,
            visible=i not in gaps,
            rereads=int(i in gaps),
        )
        for i in range(24)
    ]


async def play(rules, responses, rows=None, reader=H1):
    adapter = FakeModelAdapter(local_config(), responses)
    data = await pilot(
        adapter,
        rows=rows or records(range(9)),
        parent_id=PARENT,
        target=H1,
        proposer=reader,
        prior=[H0],
        replay=replay,
        rejected=[],
        rules=rules,
        registry=local_registry(),
        estimator=local_estimator(),
    )
    for req in adapter.requests:
        wire = payload(req, 0.2)
        assert wire["model"] == MODEL and wire["max_tokens"] == 1800
        assert not any(
            label in json.dumps(wire)
            for label in ["repairable", "conditional", "misleading_gap"]
        )
    return data, adapter.requests


@pytest.mark.parametrize("n", [8, 9])
async def test_probe_limit_in_prompt_schema_and_validation_but_no_execution(n):
    args = edit(2) | {"evidence": [f"dev-{i:02}" for i in range(9)]}
    data, reqs = await play(
        Launch(first_only=True, limit=n), [call(1, "verify_candidate", **args)]
    )
    assert data["first"] == ("verify_candidate" if n == 9 else "over_limit")
    assert data["tools"] == 0 and not data["attempts"] and not data["offered"]
    assert len(reqs) == 1 and reqs[0].tool_choice != "required"
    assert f"1 到 {n} 个已见 OBS" in reqs[0].messages[-1].content
    tool = next(t for t in reqs[0].tools if t.name == "verify_candidate")
    assert f"最多 {n} 条" in tool.description
    assert tool.parameters["properties"]["evidence"]["maxItems"] == n


async def test_gate_allows_read_then_valid_failed_check_then_empty():
    responses = [
        call(1, "read_file", path="batch_00.txt"),
        call(2, "verify_candidate", **edit(1, "dev-00")),
        done(),
    ]
    data, reqs = await play(Launch(conditional=True), responses, reader=H0)
    assert data["valid_check"] and not data["offered"] and not data["failure"]
    assert data["attempts"][0]["status"] == "failed"
    assert [r.tool_choice == "required" for r in reqs] == [True, True, False]
    assert {t.name for t in reqs[0].tools} == {"read_file", "verify_candidate"}
    assert [t.name for t in reqs[1].tools] == ["verify_candidate"]
    assert (
        "dev-00" not in data["turns"][0]["seen"]
        and "dev-00" in data["turns"][1]["seen"]
    )


async def test_read_discovers_gap_and_reserves_last_slot():
    data, reqs = await play(
        Launch(conditional=True),
        [
            call(1, "read_file", path="batch_00.txt"),
            call(2, "verify_candidate", **edit(2, "dev-00")),
            reply(content='{"keep":[1]}'),
        ],
        records(range(3)),
        H0,
    )
    assert [r.tool_choice == "required" for r in reqs] == [False, True, False]
    assert data["offered"] == [{"max_matches": 6, "context_lines": 2}]


async def test_illegal_exit_preserved_without_retry_and_no_gap_can_exit():
    for cond, gaps, expected in [
        (False, range(9), None),
        (True, [], None),
        (True, range(9), "required_check_bypassed"),
    ]:
        d, req = await play(Launch(conditional=cond), [done()], records(gaps))
        assert len(req) == 1 and d["failure"] == expected and not d["valid_check"]
        assert d["first"] == "keep_empty"
    d, _ = await play(Launch(first_only=True), [reply(content="not json")])
    assert d["first"] == "invalid_terminal"


async def test_no_credit_for_citing_only_nonmissing_evidence_or_unseen():
    data, reqs = await play(
        Launch(conditional=True),
        [call(1, "verify_candidate", **edit(1, "dev-10")), done()],
    )
    assert (
        reqs[-1].tool_choice == "required"
        and not data["valid_check"]
        and data["failure"]
    )
    assert not verified(data["attempts"])
    data, _ = await play(
        Launch(conditional=True),
        [call(1, "verify_candidate", **edit(1, "dev-00")), done()],
        reader=H0,
    )
    assert data["first"] == "invalid_citations" and not data["valid_check"]


def test_trigger_requires_single_legal_remaining_coordinate():
    rows = records(range(3))
    rows[1] = rows[1].model_copy(update={"count": 7})
    rows[2] = rows[2].model_copy(update={"distance": 0, "count": 8})
    rows[3] = rows[3].model_copy(update={"rereads": 1})
    check = VerifyCandidate(rows, parent_id=PARENT, target=H1, replay=replay)
    assert potential(check) == []
    check.seen.update(check.rows)
    assert potential(check) == ["dev-00", "dev-02"]
    check.forbidden.update(
        [Retention(max_matches=8), Retention(max_matches=6, context_lines=2)]
    )
    assert not potential(check)
    msg = Message(role="assistant", content='{"keep":[1]}')
    assert first_action(msg, check, {}, 8) == "invalid_terminal"
    with pytest.raises(ValueError):
        Launch(limit=9)
