"""按版复核使用真实工作区文件和任务引用。模型由既有交付夹具替代。"""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from app.task import TaskStatus
from app.tools.base import ToolNotApplied
from tests.offline.task.test_dependencies import (
    DRAFT,
    REORDERED,
    accept,
    new_task,
    ref,
    session,
    setup,
    snapshot,
    weekly,  # noqa: F401
)


async def allowed():
    pass


@pytest.fixture
async def delivered(weekly):  # noqa: F811
    env = weekly
    env.done = await accept(env, env.draft, DRAFT)
    env.scope = await env.deps.preview_review(ref(env.done))
    return env


def change(env):
    (env.root / "orders.csv").write_bytes(b"amount\n1\n4\n")


async def another_report(env):
    other = await env.deps.revise(
        ref(await new_task(env, "summary")),
        path="summary.md",
        publish=True,
        exact_content="摘要 3",
    )
    draft = await env.deps.grant(ref(env.total), ref(other))
    return await accept(env, draft, "摘要 3")


async def test_review_preview_freezes_references_without_content(
    delivered, monkeypatch
):
    env = delivered
    guard = AsyncMock()
    original = await env.deps._graph()

    def no_calculation(*_):
        pytest.fail("核对原版本不应重新测算")

    monkeypatch.setattr("app.verification.csv_sum._total", no_calculation)
    with monkeypatch.context() as m:
        m.setattr("app.task.dependencies.read_source", no_calculation)
        m.setattr(env.service, "readback", no_calculation)
        scope = await env.deps.preview_review(ref(env.done))
    assert scope["target"] == ref(env.done).model_dump()
    assert [t["path"] for t in scope["items"]] == ["weekly.md", "sum.md"]
    assert scope["items"][1]["input_path"] == "orders.csv"
    assert scope["items"][1]["input_version"] == env.total.delivery.input_version
    assert scope["dependents"] == []
    assert "private-" not in str(scope) and "结论" not in str(scope)
    assert "exact_content" not in str(scope) and str(env.root) not in str(scope)
    assert env.done.dependencies[0].grant_id not in str(scope)
    proof = await env.deps.observe_review(json.loads(json.dumps(scope)), guard)
    assert proof["status"] == "satisfied" and proof["affected"] == []
    assert guard.await_count >= 5
    assert await env.deps.apply_review(scope, proof, guard)
    assert await env.deps._graph() == original
    assert await env.deps.current_review_target(scope, proof) == ref(env.done)
    with pytest.raises(ValueError):
        await env.deps.preview_review(ref(env.other))


async def test_confirmed_change_reopens_only_dependent_branch(delivered, monkeypatch):
    env = delivered
    sibling = await another_report(env)
    assert not await env.deps.validate_review(env.scope)
    scope = await env.deps.preview_review(ref(env.done))
    assert [n["path"] for n in scope["dependents"]] == ["summary.md"]
    original = await env.deps._graph()
    change(env)
    readback = AsyncMock(wraps=env.service.readback)
    monkeypatch.setattr(env.service, "readback", readback)
    proof = await env.deps.observe_review(scope, allowed)
    assert proof["status"] == "unsatisfied"
    assert proof["changed"] == [env.total.id]
    assert set(proof["affected"]) == {env.total.id, env.done.id, sibling.id}
    assert not any(
        c.args[0].id == sibling.verified_artifact_id for c in readback.await_args_list
    )
    assert await env.deps._graph() == original
    assert await env.deps.apply_review(scope, proof, allowed)
    graph = await env.deps._graph()
    assert graph[env.other.id] == env.other
    for task in (env.done, env.total, sibling):
        updated = graph[task.id]
        assert updated.status is TaskStatus.ACTIVE and updated.review_required
        assert updated.revision == task.revision + 1
    assert await env.deps.apply_review(scope, proof, allowed)
    assert await env.deps._graph() == graph
    assert await env.deps.current_review_target(scope, proof) == ref(graph[env.done.id])
    assert not await env.deps.validate_review(scope)
    assert not await env.deps.validate_review(scope, {**proof, "ticket": "stale"})
    assert await snapshot(env, env.done) == DRAFT.encode()
    assert await snapshot(env, env.total) == "合计=3".encode()


async def test_replacement_of_only_final_document_keeps_verified_total(delivered):
    env = delivered
    (env.root / "weekly.md").write_text(REORDERED, encoding="utf-8")
    proof = await env.deps.observe_review(env.scope, allowed)
    assert proof["affected"] == [env.done.id]
    assert await env.deps.apply_review(env.scope, proof, allowed)
    assert (await env.tasks.get(env.done.id)).review_required
    assert await env.tasks.get(env.total.id) == env.total


@pytest.mark.parametrize("kind", ["csv", "copy", "document"])
async def test_transient_unavailable_never_erases_verification(
    delivered, monkeypatch, kind
):
    env = delivered
    original = await env.deps._graph()
    with monkeypatch.context() as m:

        def unavailable(*_):
            raise PermissionError()

        if kind == "csv":
            m.setattr("app.verification.csv_sum.checked_file", unavailable)
        elif kind == "copy":
            m.setattr(env.service, "readback", AsyncMock(side_effect=PermissionError()))
        else:
            m.setattr("app.task.dependencies.checked_file", unavailable)
        proof = await env.deps.observe_review(env.scope, allowed)
        assert proof["status"] == "unknown" and proof["affected"] == []
        assert await env.deps.apply_review(env.scope, proof, allowed)
        with pytest.raises(ValueError, match="暂时无法核实"):
            await env.deps.review(ref(env.done))
        assert await env.deps._graph() == original
    assert (await env.deps.observe_review(env.scope, allowed))["status"] == "satisfied"
    assert await env.deps.review(ref(env.done)) == (env.done, None)


async def test_unknown_blocks_execution_without_revoking_grant(weekly, monkeypatch):  # noqa: F811
    env = weekly
    current = session(env, env.draft)
    original = await env.deps._graph()
    with monkeypatch.context() as m:
        m.setattr("app.task.dependencies.read_source", lambda *_: None)
        with pytest.raises(ToolNotApplied):
            await env.deps.check_locked(env.draft, current)
    await env.deps.check_locked(env.draft, current)
    assert await env.deps._graph() == original


@pytest.mark.parametrize("mutation", ["revoke", "delete", "revise", "new_consumer"])
async def test_changed_authorization_discards_outstanding_observation(
    delivered, mutation
):
    env = delivered
    (env.root / "weekly.md").write_text(REORDERED, encoding="utf-8")
    proof = await env.deps.observe_review(env.scope, allowed)
    if mutation == "revoke":
        await env.deps.revoke(ref(env.done), env.done.dependencies[0].grant_id)
    elif mutation == "delete":
        await env.tasks.delete(env.total.id)
    elif mutation == "revise":
        await env.deps.revise(ref(env.done), publish=True, exact_content=REORDERED)
    else:
        await another_report(env)
    original = await env.deps._graph()
    guard = AsyncMock()
    assert not await env.deps.apply_review(env.scope, proof, guard)
    assert not await env.deps.validate_review(env.scope, proof)
    assert await env.deps.current_review_target(env.scope, proof) is None
    assert (await env.deps.observe_review(env.scope, guard))["status"] == "revoked"
    guard.assert_not_awaited()
    assert await env.deps._graph() == original


async def test_revoke_during_read_stops_further_business_reads(delivered, monkeypatch):
    env = delivered
    entered = asyncio.Event()
    release = asyncio.Event()
    prior = env.service.readback

    async def delayed(*args, **kwargs):
        result = await prior(*args, **kwargs)
        entered.set()
        await release.wait()
        return result

    def forbidden(*_):
        pytest.fail("撤权后读取了源表")

    monkeypatch.setattr(env.service, "readback", delayed)
    monkeypatch.setattr("app.task.dependencies.read_source", forbidden)
    async with asyncio.timeout(5):
        reading = asyncio.create_task(env.deps.observe_review(env.scope, allowed))
        await entered.wait()
        try:
            await env.deps.revoke(ref(env.done), env.done.dependencies[0].grant_id)
        finally:
            release.set()
        assert (await reading)["status"] == "revoked"
    assert await env.tasks.get(env.total.id) == env.total


async def test_guard_failure_before_read_or_commit(delivered, monkeypatch):
    env = delivered
    original = await env.deps._graph()
    change(env)
    denied = AsyncMock(side_effect=PermissionError())
    with monkeypatch.context() as m:
        read = AsyncMock()
        m.setattr(env.service, "readback", read)
        with pytest.raises(PermissionError):
            await env.deps.observe_review(env.scope, denied)
        read.assert_not_awaited()
    proof = await env.deps.observe_review(env.scope, allowed)
    with pytest.raises(PermissionError):
        await env.deps.apply_review(env.scope, proof, denied)
    assert await env.deps._graph() == original


async def test_recovery_after_interrupted_invalidation(
    delivered, tmp_path, monkeypatch
):
    env = delivered
    change(env)
    proof = await env.deps.observe_review(env.scope, allowed)
    prior = env.tasks._write

    async def interrupted(task):
        await prior(task)
        raise OSError("simulated interruption after first atomic rename")

    monkeypatch.setattr(env.tasks, "_write", interrupted)
    with pytest.raises(OSError):
        await env.deps.apply_review(env.scope, proof, allowed)
    assert (await env.tasks.get(env.total.id)).review_required
    assert await env.tasks.get(env.done.id) == env.done
    for _ in range(2):
        restored = await setup(tmp_path)
        assert await restored.deps.validate_review(env.scope, proof)
        assert await restored.deps.apply_review(env.scope, proof, allowed)
        for old in (env.total, env.done):
            task = await restored.tasks.get(old.id)
            assert task.review_required and task.revision == old.revision + 1
        assert await restored.tasks.get(env.other.id) == env.other


async def test_fence_serializes_final_receipt_and_task_delete(delivered):
    env = delivered
    async with env.deps.review_fence(env.scope) as authorized:
        assert authorized
        deleting = asyncio.create_task(env.tasks.delete(env.total.id))
        await asyncio.sleep(0)
        assert not deleting.done()
    assert await deleting
    assert not await env.deps.validate_review(env.scope)


async def test_offline_root_keeps_unknown_until_authorization_changes(
    delivered, monkeypatch
):
    env = delivered
    read = AsyncMock()
    monkeypatch.setattr(env.service, "readback", read)
    original = await env.deps._graph()
    with monkeypatch.context() as m:

        def offline(*_):
            raise ValueError("drive temporarily offline")

        m.setattr("app.task.dependencies.workspace_identity", offline)
        proof = await env.deps.observe_review(env.scope, allowed)
        assert proof["status"] == "unknown"
        assert not await env.deps.validate_review(env.scope)
        assert await env.deps.validate_review(env.scope, proof)
        assert await env.deps._graph() == original
        await env.deps.revoke(ref(env.done), env.done.dependencies[0].grant_id)
        assert not await env.deps.validate_review(env.scope, proof)
        assert (await env.deps.observe_review(env.scope, allowed))[
            "status"
        ] == "revoked"
    read.assert_not_awaited()


async def test_workspace_replaced_at_same_path_cannot_inherit_access(
    delivered, tmp_path, monkeypatch
):
    env = delivered
    read = AsyncMock()
    monkeypatch.setattr(env.service, "readback", read)
    env.root.rename(tmp_path / "old-workspace")
    env.root.mkdir()
    assert (await env.deps.observe_review(env.scope, allowed))["status"] == "revoked"
    assert not await env.deps.validate_review(env.scope, {"status": "unknown"})
    read.assert_not_awaited()


async def test_managed_digest_change_is_evidence_of_mismatch(delivered):
    env = delivered
    copy = await env.service.file_path(env.done.verified_artifact_id)
    copy.write_text(REORDERED, encoding="utf-8")
    proof = await env.deps.observe_review(env.scope, allowed)
    assert proof["status"] == "unsatisfied"
    assert proof["changed"] == [env.done.id]
    assert await env.deps.apply_review(env.scope, proof, allowed)
    assert (await env.tasks.get(env.done.id)).review_required
    assert await env.tasks.get(env.total.id) == env.total


async def test_full_graph_only_checked_at_edges_of_background_observation(
    delivered, monkeypatch
):
    env = delivered
    scan = AsyncMock(wraps=env.deps._graph)
    monkeypatch.setattr(env.deps, "_graph", scan)
    proof = await env.deps.observe_review(env.scope, allowed)
    assert proof["status"] == "satisfied"
    assert scan.await_count == 2


async def test_generation_change_after_apply_revokes_old_link(delivered):
    env = delivered
    change(env)
    proof = await env.deps.observe_review(env.scope, allowed)
    assert await env.deps.apply_review(env.scope, proof, allowed)
    source = await env.tasks.get(env.total.id)
    _, observed = await env.deps.review(ref(source))
    revision = await env.deps.revise(
        ref(source), publish=True, expected_input_version=observed
    )
    total = await accept(env, revision, "合计=5")
    assert not await env.deps.apply_review(env.scope, proof, allowed)
    assert await env.deps.current_review_target(env.scope, proof) is None
    stale = await env.tasks.get(env.done.id)
    approved = await env.deps.grant(ref(total), ref(stale))
    # 逐字稿由用户明确确认。原文仍写 3，只可证明采用了新引用和指定文本。
    revised = await env.deps.revise(ref(approved), publish=True, exact_content=DRAFT)
    final = await accept(env, revised, DRAFT)
    new_scope = await env.deps.preview_review(ref(final))
    result = await env.deps.observe_review(new_scope, allowed)
    assert result["status"] == "satisfied"
    assert "版本" in result["reason"] and "数字" not in result["reason"]
    assert await snapshot(env, final) == DRAFT.encode()
    assert await snapshot(env, total) == "合计=5".encode()
