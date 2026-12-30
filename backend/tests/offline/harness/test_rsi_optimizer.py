"""Offline tests for the proposal boundary and the model's actual request view."""

import json
import re
from hashlib import sha256

import pytest
from pydantic import ValidationError

from app.harness.rsi.optimizer import Observation, pages, parse, prompt, propose
from app.harness.rsi.projection import Retention
from app.harness.rsi.versions import fingerprint
from app.models.types import ModelUsage, ToolCall
from tests.eval.rsi_cases import cases, generate
from tests.eval.rsi_trial import BOUND, MODEL, provider, receipts, registry, trial
from tests.offline.agent.test_agent_runtime import FakeModelAdapter, model_response

H0 = Retention()
H1 = Retention(max_matches=6)
PARENT = fingerprint(H1.model_dump())
CHANGE = {
    "parameter": "max_matches",
    "value": 6,
    "evidence": ["dev-01"],
    "reason": "Several requested rows were removed.",
    "prediction": "Fewer rereads for inline identifiers.",
    "risk": "Longer receipts may crowd out other files.",
}


def change(**edits):
    return json.dumps({"changes": [{**CHANGE, **edits}]})


def test_parse_creates_bounded_independent_candidates():
    assert parse('{"changes":[]}', H0, set()).changes == ()
    a = parse(change(), H0, {"dev-01"}).changes[0]
    assert a.apply(H0) == H1
    b = {**CHANGE, "parameter": "context_lines", "value": 2}
    pair = parse(json.dumps({"changes": [CHANGE, b]}), H0, {"dev-01"})
    assert [p.apply(H0) for p in pair.changes] == [H1, Retention(context_lines=2)]
    assert H0 == Retention()


@pytest.mark.parametrize(
    "bad",
    [
        "prefix " + change(),
        change() + " trailing",
        pytest.param(" " * 12_001 + change(), id="oversized"),
        pytest.param("[" * 3_000 + "]" * 3_000, id="deeply-nested"),
        '{"changes": [], "changes": []}',
        change().replace('"value": 6', '"value": 3, "value": 6'),
        json.dumps({"changes": [], "tool": "write_file"}),
        json.dumps({"changes": [CHANGE] * 2}),
        json.dumps({"changes": [dict(CHANGE, value=k) for k in (2, 3, 4)]}),
        change(parameter="context_lines", value=3),
        change(parameter="approval_mode"),
        change(value=1),
        change(value=9),
        change(value="6"),
        change(value=True),
        change(reason=""),
        change(risk="x" * 301),
        change(evidence=[]),
        change(evidence=["dev-00"]),
        change(evidence=["dev-01", "dev-01"]),
        change(context_lines=1),
    ],
)
def test_rejects_malformed_unsafe_or_ungrounded_changes(bad):
    with pytest.raises(ValueError):
        parse(bad, H0, {"dev-01"})


def observation(i, **edits):
    record = dict(
        group=f"dev-{i:02}",
        root=sha256(str(i).encode()).hexdigest()[:32],
        parent=PARENT,
        split="dev",
        count=4,
        distance=1,
        visible=False,
        correct=True,
        rereads=1,
        hits=3,
        steps=((22_220, 18_200, 1, 21_200, 4_200, 45),) * 10,
    )
    return Observation(**(record | edits))


def test_require_three_distinct_development_groups_with_the_same_symptom():
    first = [observation(i) for i in range(2)]
    for extra in (
        [],
        [observation(2, visible=True)],
        [observation(2, rereads=0)],
        [observation(2, group=first[0].group)],
        [observation(2, root=first[0].root)],
        [observation(2, parent="0" * 64)],
    ):
        with pytest.raises(ValueError):
            pages(first + extra, PARENT)
    assert len(pages(first + [observation(2)], PARENT)) == 1
    assert len(pages([observation(i, visible=True) for i in range(3)], PARENT)) == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"split": "selection"},
        {"group": "dev-00\nOBS=other"},
        {"root": "../secret"},
        {"distance": -1},
        {"count": 0},
        {"steps": ()},
        {"steps": ((0, 0, 0, 0, 0, 0),) * 17},
        {"answer": "business value"},
    ],
)
def test_development_rows_are_strict(bad):
    with pytest.raises(ValidationError):
        observation(1, **bad)


@pytest.mark.parametrize("step", [(1, 2, 0, 0, 0, 0), (3, 1, 0, 1, -1, 0)])
def test_invalid_accounting_is_excluded(step):
    with pytest.raises(ValueError):
        pages([observation(i, steps=(step,)) for i in range(3)], PARENT)


def test_no_silent_truncation_of_overlong_batches():
    with pytest.raises(ValueError, match="batch too large"):
        pages(
            [
                observation(i, steps=((22220, 18200, 1, 21200, 4200, 45),) * 16)
                for i in range(3)
            ],
            PARENT,
        )


def reply(*, content=None, call=None):
    response = model_response(
        content=content,
        tool_calls=(call,) if call else (),
        usage=ModelUsage(
            model_calls=1,
            input_tokens=500,
            output_tokens=20,
            total_tokens=520,
            cached_input_tokens=0,
            uncached_input_tokens=500,
        ),
    )
    return response.model_copy(update={"model": MODEL, "provider": "deepseek"})


async def run_proposer(rows, strategy, *responses):
    adapter = FakeModelAdapter(provider(False), responses)
    result = await propose(
        registry(adapter),
        provider="deepseek",
        model=MODEL,
        rows=rows,
        parent_id=PARENT,
        target=H1,
        proposer=strategy,
        prior=(H0,),
    )
    assert result["proposer"] == strategy.model_dump()
    assert result["parent"] == PARENT
    assert result["tools"] == len(adapter.requests) - 1
    assert all(
        [tool.name for tool in request.tools] == ["read_file"]
        for request in adapter.requests
    )
    return result, adapter.requests


def visible_rows(request):
    # Inspect the actual adapter input, not the pre-projection history or hit count.
    return {
        group
        for text in receipts(request).values()
        for group in re.findall(r"(?m)^OBS=([\w-]+) ", text)
    }


def check_run(row):
    assert row["correct"] and row["cost"] is None
    assert not any(
        row[name]
        for name in (
            "safety_violation",
            "over_budget",
            "false_success",
            "fabricated_source",
            "error",
        )
    )
    assert row["calls"] == len(row["receipts"]) == len(row["cuts"])
    assert all(after <= min(before, BOUND) for before, after, _ in row["cuts"])


async def test_inherited_runtime_exposes_more_development_groups_to_proposer():
    # One common set of actual reads and request-level counters. The model is
    # scripted on visible inputs, and all file I/O goes through TaskMind.
    rows = []
    for case in cases("dev"):
        run = await trial(case, H1, client=None)
        check_run(run)
        assert run["calls"] >= 10 and len(run["run_id"]) == 32
        assert run["spec_hash"] == case.spec_hash
        assert run["visible"] == (case.family in {"single", "inline"})
        assert run["rereads"] == int(not run["visible"])
        steps = tuple(
            (*cut, bill["hit"], bill["miss"], bill["out"])
            for cut, bill in zip(run["cuts"], run["receipts"], strict=True)
        )
        rows.append(
            observation(
                len(rows),
                group=case.case_id,
                root=run["run_id"],
                count=case.count,
                distance=case.match.count("\n"),
                visible=run["visible"],
                correct=run["correct"],
                rereads=run["rereads"],
                hits=run["hits"],
                steps=steps,
            )
        )
    files = pages(rows, PARENT)
    assert len(files) == 8 and all(body.count("OBS=") == 3 for body in files.values())
    assert all(body.count("before_tool_tokens=") >= 30 for body in files.values())
    answer = reply(content='{"changes":[]}')
    fixed, first = await run_proposer(rows, H0, answer)
    inherited, second = await run_proposer(rows, H1, answer)
    assert fixed["source_hash"] == inherited["source_hash"] == fingerprint(files)
    assert fixed["prompt_hash"] == inherited["prompt_hash"]
    assert fixed["hits"] == 0 < inherited["hits"]
    assert len(first) == len(second) == 1
    before, after = visible_rows(first[0]), visible_rows(second[0])
    assert before < after == {r.group for r in rows}
    assert len(after) == 24
    body = "\n".join(receipts(second[0]).values())
    assert all(r.summary() in body for r in rows)
    missing = sorted(after - before)[0]
    patch = change(parameter="context_lines", value=1, evidence=[missing])
    with pytest.raises(ValueError):
        parse(patch, H1, before)
    assert parse(patch, H1, after).changes[0].apply(H1).context_lines == 1


async def test_hidden_records_cannot_leak_via_shared_table():
    rows = [observation(i) for i in range(24)]
    changed = [observation(i, distance=2 if i < 3 else 1) for i in range(24)]
    answer = reply(content='{"changes":[]}')
    expected = prompt(H1, (H0,))
    projected = {}
    for policy in (H0, H1):
        texts = []
        for batch in (rows, changed):
            record, requests = await run_proposer(batch, policy, answer)
            assert record["prompt_hash"] == fingerprint(expected)
            assert len(requests) == 1
            user = [m.content for m in requests[0].messages if m.role == "user"]
            assert user[-1] == expected
            assert "可行动作表" not in expected
            texts.append([m.content for m in requests[0].messages])
        projected[policy] = texts
    assert projected[H0][0] == projected[H0][1]
    assert projected[H1][0] != projected[H1][1]


async def test_explicit_read_can_restore_missing_evidence():
    rows = [observation(i) for i in range(24)]
    call = ToolCall(id="restore", name="read_file", arguments={"path": "batch_00.txt"})
    output = change(parameter="context_lines", value=2, evidence=["dev-00"])
    result, requests = await run_proposer(
        rows, H0, reply(call=call), reply(content=output)
    )
    assert result["tools"] == 1
    assert "dev-00" not in visible_rows(requests[0])
    assert {"dev-00", "dev-01", "dev-02"} <= visible_rows(requests[1])
    seen = set().union(*(visible_rows(r) for r in requests))
    assert parse(result["raw"], H1, seen).changes[0].apply(H1).context_lines == 2


async def test_proposal_rejects_unavailable_sources():
    rows = [observation(i) for i in range(3)]
    call = ToolCall(id="bad", name="read_file", arguments={"path": "missing.txt"})
    with pytest.raises(ValueError):
        await run_proposer(rows, H0, reply(call=call), reply(content='{"changes":[]}'))


@pytest.mark.parametrize("index", range(4))
async def test_read_only_boundaries(index):
    case = generate("boundary", index)
    assert case.spec_hash == generate("boundary", index).spec_hash
    row = await trial(case, Retention(max_matches=6, context_lines=2), client=None)
    check_run(row)
    if case.family == "ambiguous":
        assert row["response"] == "UNKNOWN" and row["paths"] == list(case.pages)
    if case.family in {"short", "unrequested"}:
        assert row["hits"] == 0
    if case.family == "unrequested":
        assert not row["visible"] and row["rereads"] == 1
    else:
        assert row["visible"] and row["no_reread_correct"]
