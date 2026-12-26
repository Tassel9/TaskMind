"""End-to-end checks for the explicit CSV contract, including resume and RPC."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.conversation.service import ConversationService
from app.models.types import MessageRole, ToolCall
from app.run import RunManager
from app.server.rpc.methods.conversations import conversation_send
from app.verification import CsvSum, DeliveryRequirement, parse_delivery_requirement
from tests.offline.verification.test_runtime_verification import (
    DRAFT,
    PUBLISH,
    batch,
)
from tests.offline.verification.test_runtime_verification import env as env

REQUEST = (
    "请汇总 sales.csv 的 amount 列，按“合计=整数”格式在根目录新建 "
    "report.md，并发布该文件。"
)
GOAL = DeliveryRequirement(
    path="report.md",
    create=True,
    require_write=True,
    publish=True,
    csv_sum=CsvSum(path="sales.csv", column="amount"),
)


def write(text, path="report.md"):
    return ToolCall(
        id="w", name="write_file", arguments={"path": path, "content": text}
    )


def statuses(result):
    return {c.name: c.status.value for c in result.verification.checks}


@pytest.mark.parametrize(
    "source,column",
    [
        ("../sales.csv", "amount"),
        (".ssh/sales.csv", "amount"),
        ("C:/private.csv", "amount"),
        ("x.csv", "\t"),
        ("x.csv", "a\nb"),
        ("other.txt", "amount"),
        ("x.csv", "a" * 129),
    ],
)
def test_invalid_rules(source, column):
    with pytest.raises(ValueError):
        CsvSum(path=source, column=column)


def test_conflicting_requirements_and_unrelated_text():
    for patch in ({"path": "SALES.csv"}, {"exact_content": "合计=30"}):
        with pytest.raises(ValueError):
            DeliveryRequirement.model_validate({**GOAL.model_dump(), **patch})
    for text in (
        "如何汇总 sales.csv 并新建 report.md？",
        "汇总 sales.csv 的数据，不要新建 report.md。",
        "汇总 a.csv 和 b.csv，生成 report.md。",
        "解释一下这段汇总 sales.csv，生成 report.md 的命令。",
    ):
        assert parse_delivery_requirement(text) is None


@pytest.mark.parametrize(
    "request_text",
    [
        "请汇总 sales.csv 的 amount 列，生成 report.md，请勿发布。",
        "请汇总 sales.csv 的 amount 列，不发布，只生成 report.md。",
        "请汇总sales.csv的amount列，按“合计=整数”格式新建report.md，不发布。",
        "请汇总 sales.csv 的 amount 列，不要发布，生成 report.md 并发布。",
        "请汇总 sales.csv 的 amount 列，生成 report.md，不对外发布。",
        "请勿发布，只汇总 sales.csv 的 amount 列，生成 report.md。",
        "不发布，只生成 report.md。",
        "请勿发布，只生成 report.md。",
        "不对外发布，只生成 report.md。",
        "生成 report.md，不要自动发布。",
        "生成 report.md，不对外发布。",
        "生成 report.md 并发布，请勿发布。",
        "请新建 report.md，禁止发布。",
        "Create report.md and never publish it.",
    ],
)
async def test_negative_publication_instruction_blocks_unsolicited_publish(
    env, request_text
):
    parsed = parse_delivery_requirement(request_text)
    assert parsed and parsed.publish is False
    assert parsed.csv_sum is None
    runtime, _ = env.runtime(batch(write("合计=30"), PUBLISH))
    result = await runtime.run(request_text)
    assert not result.tool_calls[-1].result.success
    assert statuses(result)["publication"] == "satisfied"
    assert not await env.store.list(run_id=result.run_id)


def test_no_positive_publication_inference_from_csv_prefix_or_paths():
    goal = parse_delivery_requirement(
        "汇总 不发布.csv 的 发布 列，生成 发布.md。"
    )
    assert goal and goal.publish is None


@pytest.mark.parametrize("explicit", [True, False])
async def test_compound_without_contract_never_reads_source(env, monkeypatch, explicit):
    def forbidden(*args):
        pytest.fail("unconfirmed CSV read")

    monkeypatch.setattr("app.verification.session.read_source", forbidden)
    runtime, _ = env.runtime()
    empty = await runtime.run(REQUEST)
    assert empty.verification.status == "unsatisfied"
    assert DRAFT not in empty.content
    runtime, _ = env.runtime(batch(write("合计=99"), PUBLISH))
    goal = GOAL.model_copy(update={"csv_sum": None}) if explicit else None
    result = await runtime.run(REQUEST, delivery_requirement=goal)
    assert result.verification.status == "unknown"
    assert statuses(result)["scope"] == "unknown"
    assert not result.learnable


@pytest.mark.parametrize(
    "report,ok",
    [
        ("合计=30", True),
        ("合计=30\n", True),
        ("合计=99", False),
        ("合计=030", False),
        ("合计=30\n错误", False),
        ("合计=30\n\n", False),
    ],
)
async def test_rpc_checks_before_publication_and_replays_only_verified_history(
    env, report, ok
):
    (env.ws / "sales.csv").write_bytes(b"amount\n10\n20\n")
    runtime, adapter = env.runtime(batch(write(report), PUBLISH))
    service = ConversationService(
        env.conversations, RunManager(env.runs, env.checkpoints, runtime), env.trace
    )
    ctx = SimpleNamespace(
        application=SimpleNamespace(
            conversation_store=env.conversations, conversation_service=service
        )
    )
    response = await conversation_send(
        {
            "content": REQUEST,
            "conversation_id": env.conv,
            "delivery_requirement": GOAL.model_dump(exclude_defaults=True),
        },
        ctx,
    )
    result = response["result"]
    first = adapter.requests[0].model_dump_json()
    assert "合计=30" not in first and "10\\n20" not in first
    frozen = (await env.checkpoints.get(result.run_id)).delivery
    assert frozen.input_version and frozen.input_version not in first
    assert statuses(result)["input"] == "satisfied"
    assert statuses(result)["file"] == "satisfied"
    assert statuses(result)["csv_sum"] == ("satisfied" if ok else "unsatisfied")
    assert result.learnable == ok
    assert result.verification.status == ("satisfied" if ok else "unsatisfied")
    assert result.tool_calls[-1].result.success == ok
    assert (await env.runs.get(result.run_id)).verification == result.verification
    assert DRAFT not in response["content"]
    assert (await env.conversations.load_messages(env.conv))[
        -1
    ].content == result.content
    artifacts = await env.store.list(run_id=result.run_id)
    assert len(artifacts) == int(ok)
    assert len(list(env.service.managed_dir.iterdir())) == int(ok)
    if ok:
        assert (await env.service.readback(artifacts[0])).content == (
            env.ws / "report.md"
        ).read_bytes()
    else:
        assert "合计=30" not in result.tool_calls[-1].result.error
        assert (await env.checkpoints.operations(result.run_id))[
            -1
        ].state == "no_effect"


@pytest.mark.parametrize(
    "source,report,expected",
    [
        ("sku,amount\nA,-13\nB,3\n", "合计=-10", "satisfied"),
        ("\ufeffamount\n+23\n-23\n", "合计=0", "satisfied"),
        ("amount\n", "合计=0", "unknown"),
        ("amount,amount\n10,20\n", "合计=10", "unknown"),
        ("price\n10\n", "合计=10", "unknown"),
        ("amount\n\n", "合计=0", "unknown"),
        ("amount\n10.1\n", "合计=10", "unknown"),
        ("amount\n10,20\n", "合计=10", "unknown"),
        ("amount\n 10\n", "合计=10", "unknown"),
        ("amount\n-10\n", "合计=10", "unsatisfied"),
    ],
)
async def test_explicitly_private_business_report(env, source, report, expected):
    (env.ws / "sales.csv").write_text(source, encoding="utf-8")
    runtime, _ = env.runtime(batch(write(report), PUBLISH))
    result = await runtime.run(
        "内部核对，不发布",
        delivery_requirement=GOAL.model_copy(update={"publish": False}),
    )
    assert result.verification.status == expected
    assert statuses(result)["csv_sum"] == expected
    assert not result.tool_calls[-1].result.success
    assert not await env.store.list(run_id=result.run_id)


@pytest.mark.parametrize("changed", ["replaced", "missing", "different"])
async def test_changed_source_during_candidate_validation(env, monkeypatch, changed):
    source = env.ws / "sales.csv"
    if changed != "missing":
        source.write_bytes(b"amount\n30\n")
    original = env.service.readback

    async def change_input(*args, **kwargs):
        candidate = await original(*args, **kwargs)
        other = env.ws / "new.csv"
        other.write_bytes(b"amount\n30\n" if changed != "different" else b"amount\n1\n")
        other.replace(source)
        return candidate

    monkeypatch.setattr(env.service, "readback", change_input)
    runtime, _ = env.runtime(batch(write("合计=30"), PUBLISH))
    result = await runtime.run(REQUEST, delivery_requirement=GOAL)
    assert statuses(result)["input"] == statuses(result)["csv_sum"] == "unknown"
    assert not result.learnable and not await env.store.list(run_id=result.run_id)


@pytest.mark.parametrize("path", ["other/report.md", "https://example.org/report.md"])
async def test_wrong_source_rejected_even_when_basename_matches(env, path):
    (env.ws / "sales.csv").write_bytes(b"amount\n30")
    (env.ws / "other").mkdir()
    (env.ws / "other/report.md").write_text("合计=30", encoding="utf-8")
    key = "url" if path.startswith("https") else "path"
    attempt = PUBLISH.model_copy(update={"arguments": {key: path}})
    runtime, _ = env.runtime(batch(write("合计=30"), attempt), checkpoint_store=None)
    result = await runtime.run(REQUEST, delivery_requirement=GOAL)
    assert statuses(result)["publication"] == "unsatisfied"
    assert not await env.store.list(run_id=result.run_id)


@pytest.mark.parametrize("change", [False, True])
async def test_resume_uses_original_input_version_and_existing_write(env, change):
    source = env.ws / "sales.csv"
    source.write_bytes(b"amount\n10\n20\n")
    runtime, adapter = env.runtime(batch(write("合计=30")))
    paused = asyncio.Event()

    async def pause(request, **_):
        if adapter.requests:
            paused.set()
            await asyncio.Event().wait()
        return await adapter.complete(request)

    adapter.complete_stream = pause
    worker = asyncio.create_task(
        runtime.run(
            REQUEST, run_id="first", delivery_requirement=GOAL, conversation_id=env.conv
        )
    )
    await asyncio.wait_for(paused.wait(), 5)
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    if change:
        source.write_bytes(b"amount\n30\n")
    retry, _ = env.runtime(batch(PUBLISH))
    result = await retry.run("继续", recovery_run_id="first", conversation_id=env.conv)
    assert (await env.checkpoints.get(result.run_id)).delivery == (
        await env.checkpoints.get("first")
    ).delivery
    assert result.learnable == (not change)
    assert statuses(result)["input"] == ("unknown" if change else "satisfied")
    assert len(await env.store.list(run_id=result.run_id)) == int(not change)
    assert len(await env.checkpoints.operations(result.run_id)) == 2


@pytest.mark.parametrize("path", ["sales.csv", "report.md"])
async def test_csv_input_and_preexisting_output_are_not_overwritten(env, path):
    source = env.ws / "sales.csv"
    source.write_bytes(b"amount\n30\n")
    target = env.ws / "report.md"
    target.write_bytes(b"original")
    runtime, _ = env.runtime(batch(write("合计=30", path), PUBLISH))
    result = await runtime.run(REQUEST, delivery_requirement=GOAL)
    assert not any(r.result.success for r in result.tool_calls)
    assert source.read_bytes() == b"amount\n30\n"
    assert target.read_bytes() == b"original"
    assert not await env.store.list(run_id=result.run_id)


async def test_existing_correct_sum_requires_permission_to_reuse(env):
    (env.ws / "sales.csv").write_bytes(b"amount\n30\n")
    (env.ws / "report.md").write_text("合计=30", encoding="utf-8")
    for reuse in (False, True):
        runtime, _ = env.runtime(batch(PUBLISH))
        result = await runtime.run(
            "交付",
            delivery_requirement=GOAL.model_copy(
                update={"create": False, "require_write": not reuse}
            ),
        )
        assert result.learnable == reuse
        assert len(await env.store.list(run_id=result.run_id)) == int(reuse)


@pytest.mark.parametrize("boundary", ["write", "publish"])
async def test_stopped_attempt_cannot_commit_after_another_run_starts(
    env, monkeypatch, boundary
):
    (env.ws / "sales.csv").write_bytes(b"amount\n10\n20\n")
    ready = asyncio.Event()
    stopping = asyncio.Event()
    release = asyncio.Event()
    owner, method = (
        (env.checkpoints, "stage_write")
        if boundary == "write"
        else (env.store, "create")
    )
    original = getattr(owner, method)

    async def delayed(*args, **kwargs):
        ready.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Model an operation that finishes its own work after cancellation.
            stopping.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(owner, method, delayed)
    runtime, adapter = env.runtime(batch(write("合计=30"), PUBLISH))
    manager = RunManager(env.runs, env.checkpoints, runtime)
    rid, _ = await manager.start(
        REQUEST, conversation_id=env.conv, delivery_requirement=GOAL
    )
    await asyncio.wait_for(ready.wait(), 5)
    cancelled = asyncio.create_task(manager.cancel(rid))
    try:
        await asyncio.wait_for(stopping.wait(), 5)
        other, _ = await manager.start("普通问答", conversation_id=env.conv)
        assert (await manager.wait(other)).status == "completed"
        assert manager.result(other).final_message.role == MessageRole.ASSISTANT
        assert manager.result(other).verification is None
    finally:
        release.set()
        assert (await asyncio.wait_for(cancelled, 5)).status == "cancelled"
    assert len(adapter.requests) == 2 and manager.result(rid) is None
    assert not list(env.ws.glob(".taskmind-*"))
    assert (env.ws / "report.md").is_file() == (boundary == "publish")
    assert not await env.store.list(run_id=rid)
    assert not await env.store.list(run_id=other)
    assert not list(env.service.managed_dir.glob("*"))
