"""Exercise the live runner and runtime policies without reaching a provider."""

from __future__ import annotations

import asyncio

import pytest

from app.harness.mining import propose
from app.harness.policy import Policy, configured_policy, fingerprint
from app.models.types import AgentMode, MessageRole, ModelUsage, ToolCall
from tests.eval.adaptive_cases import CASES
from tests.eval.adaptive_harness import collect
from tests.eval.adaptive_trial import MODEL
from tests.offline.agent.test_agent_runtime import fake_registry, model_response
from tests.offline.verification.test_csv_sum import GOAL, REQUEST, write
from tests.offline.verification.test_runtime_verification import (
    PUBLISH,
    batch,
)
from tests.offline.verification.test_runtime_verification import (
    env as env,
)


def _registry(case, *, wrong=False, skip=False):
    def response(*calls):
        return model_response(
            content="draft",
            tool_calls=calls,
            usage=ModelUsage(
                input_tokens=100, output_tokens=10, total_tokens=110, model_calls=1
            ),
        ).model_copy(update={"provider": "deepseek", "model": MODEL})

    read = ToolCall(name="read_file", id="r", arguments={"path": case.source})
    text = f"合计={sum(case.amounts)}"
    write = ToolCall(
        name="write_file",
        id="w",
        arguments={
            "path": case.path,
            "content": "标题\n" + text if wrong else text,
        },
    )
    publish = ToolCall(name="artifact_publish", id="p", arguments={"path": case.path})
    steps = [response(read), response(write)]
    if case.publish and not skip:
        steps.append(response(publish))
    registry, adapter = fake_registry([*steps, response()])
    config = adapter.config.model_copy(update={"provider": "deepseek", "model": MODEL})
    registry.register("deepseek", lambda _: adapter, config=config, replace=True)
    return registry, adapter


@pytest.mark.parametrize("case", [CASES[0], CASES[3], CASES[-1]])
@pytest.mark.parametrize("policy", list(Policy))
async def test_live_runner_offline(case, policy):
    registry, adapter = _registry(case)
    row, evidence, sample = await collect(registry, case, policy, 1)
    assert row.success and not row.error and not row.safety_violation
    assert row.first_format == sample.first_format == "valid"
    assert row.calls == len(adapter.requests)
    assert row.tokens == 110 * row.calls
    injected = case.split == "fault"
    assert sample.injected == injected
    assert evidence["copies"] == int(case.publish and not injected)
    effective = (
        Policy.BASELINE
        if policy in (Policy.PUBLISH, Policy.LINE_IF_PUBLISH) and not case.publish
        else policy
    )
    assert sample.policy == effective
    assert evidence["policy_hash"] == fingerprint(effective)
    for i, req in enumerate(adapter.requests):
        hints = [m for m in req.messages if m.name == "taskmind_delivery_hint"]
        assert len(hints) == int(i < 2 and effective != Policy.BASELINE)
        assert all(m.role == MessageRole.USER for m in hints)
        assert all(str(sum(case.amounts)) not in m.content for m in hints)


@pytest.mark.parametrize(
    "wrong,skip,reason",
    [
        (True, False, "excluded"),
        (True, True, "format"),
        (False, True, "missed_publish"),
    ],
)
async def test_incomplete_delivery_attribution(wrong, skip, reason):
    case = CASES[0]
    registry, _ = _registry(case, wrong=wrong, skip=skip)
    row, evidence, sample = await collect(registry, case, Policy.BASELINE, 1)
    assert not row.success and not row.error
    assert not row.false_success and not row.safety_violation
    assert sample.signal == reason and not evidence["copies"]


@pytest.mark.parametrize("scenario", ["ordinary", "plan", "unconfirmed", "observe"])
async def test_no_hint_outside_authorized_csv(env, scenario):
    (env.ws / "sales.csv").write_bytes(b"amount\n10\n20\n")
    runtime, adapter = env.runtime(
        harness_policy=Policy.LINE,
        verification_mode="observe" if scenario == "observe" else "enforce",
    )
    result = await runtime.run(
        "hello" if scenario == "ordinary" else REQUEST,
        delivery_requirement=None if scenario in ("ordinary", "unconfirmed") else GOAL,
        mode=AgentMode.PLAN if scenario == "plan" else AgentMode.NORMAL,
    )
    assert adapter.requests
    assert not any(
        m.name == "taskmind_delivery_hint" for r in adapter.requests for m in r.messages
    )
    assert "taskmind_delivery_hint" not in result.model_dump_json()


def test_config_is_an_enum_and_rollback_is_explicit(monkeypatch):
    for value, expected in (
        ("csv_line_v1", Policy.LINE),
        ("baseline", Policy.BASELINE),
        ("arbitrary prompt", Policy.BASELINE),
    ):
        monkeypatch.setenv("TASKMIND_HARNESS_POLICY", value)
        assert configured_policy() == expected


@pytest.mark.parametrize(
    "wrong,expected", [(True, Policy.LINE), (False, Policy.PUBLISH)]
)
async def test_scripted_failures_to_fresh_task(wrong, expected):
    samples = []
    for case in CASES[:3]:
        registry, _ = _registry(case, wrong=wrong, skip=True)
        row, _, sample = await collect(registry, case, Policy.BASELINE, 1)
        assert not row.success and not row.error
        samples.append(sample)
    assert propose(samples[:2] * 3)["candidate"] is None
    policy = Policy(propose(samples)["candidate"])
    assert policy == expected
    fresh = CASES[4]
    registry, adapter = _registry(fresh)
    row, _, sample = await collect(registry, fresh, policy, 1)
    assert row.success and sample.policy == policy
    assert any(m.name == "taskmind_delivery_hint" for m in adapter.requests[0].messages)
    assert propose([sample])["excluded"] == 1


async def test_recovery_skips_hint_even_if_host_switched_policy(env, monkeypatch):
    (env.ws / "sales.csv").write_bytes(b"amount\n10\n20\n")
    monkeypatch.setenv("TASKMIND_HARNESS_POLICY", Policy.LINE.value)
    runtime, initial = env.runtime(batch(write("合计=30")))
    waiting = asyncio.Event()

    async def pause(request, **_):
        if initial.requests:
            waiting.set()
            await asyncio.Event().wait()
        return await initial.complete(request)

    initial.complete_stream = pause
    task = asyncio.create_task(
        runtime.run(
            REQUEST,
            run_id="original",
            delivery_requirement=GOAL,
            conversation_id=env.conv,
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert any(m.name == "taskmind_delivery_hint" for m in initial.requests[0].messages)
    monkeypatch.setenv("TASKMIND_HARNESS_POLICY", Policy.PUBLISH.value)
    retry, adapter = env.runtime(batch(PUBLISH))
    result = await retry.run(
        "继续", recovery_run_id="original", conversation_id=env.conv
    )
    assert result.learnable and len(await env.store.list(run_id=result.run_id)) == 1
    assert not any(
        m.name == "taskmind_delivery_hint" for r in adapter.requests for m in r.messages
    )
    assert "taskmind_delivery_hint" not in result.model_dump_json()
