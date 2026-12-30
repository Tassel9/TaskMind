"""周报跨会话依赖。用真实工作区、检查点、工具与任务文件，模型只负责发工具调用。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.agent.delivery import finalize_delivery
from app.agent.result import AgentResult, AgentStopReason
from app.agent.runtime import AgentRuntime
from app.artifact import ArtifactService, SQLiteArtifactStore, register_artifact_tools
from app.checkpoint import SQLiteCheckpointStore
from app.models.types import Message, MessageRole, ToolCall
from app.server.rpc.dispatcher import RpcDispatcher
from app.server.rpc.methods import build_dispatcher
from app.server.rpc.methods.dependencies import register
from app.server.rpc.protocol import JsonRpcError
from app.task import (
    FileTaskStore,
    TaskContextProvider,
    TaskPatch,
    TaskStatus,
    register_task_tools,
)
from app.task.dependencies import TaskRef
from app.tools.base import ToolNotApplied
from app.tools.builtin.write_file import WriteFileTool
from app.tools.hooks import ToolExecutionContext
from app.tools.registry import ToolRegistry
from app.verification import CsvSum, DeliveryRequirement
from app.verification.session import DeliverySession, current_delivery
from tests.offline.agent.test_agent_runtime import fake_registry, model_response
from tests.offline.agent.test_delegation_tools import _app

DRAFT = "结论 3。\n风险可控。"
REORDERED = "风险可控。\n结论 3。"
CSV = DeliveryRequirement(
    path="sum.md",
    csv_sum=CsvSum(path="orders.csv", column="amount"),
    create=True,
    require_write=True,
    publish=True,
)


def ref(task):
    return TaskRef(
        task_id=task.id,
        conversation_id=task.owner_conversation_id,
        expected_revision=task.revision,
    )


async def setup(workspace):
    root = workspace / "workspace"
    root.mkdir(exist_ok=True)
    db = workspace / "app.db"
    checkpoints = SQLiteCheckpointStore(db)
    records = SQLiteArtifactStore(db)
    await checkpoints.initialize()
    await records.initialize()
    service = ArtifactService(records, root, managed_dir=workspace / "published")
    tasks = FileTaskStore(workspace / "tasks", artifacts=service)
    await tasks.initialize()
    registry = ToolRegistry()
    writer = WriteFileTool(root)
    registry.register(writer)
    register_artifact_tools(registry, service)
    register_task_tools(registry, tasks)
    return SimpleNamespace(
        root=root,
        tasks=tasks,
        deps=tasks.dependencies,
        checkpoints=checkpoints,
        records=records,
        service=service,
        registry=registry,
        writer=writer,
    )


async def accept(env, task, text, *, goal=None):
    req = goal or task.delivery.requirement
    write = ToolCall(
        id="write",
        name="write_file",
        arguments={"path": req.path, "content": text},
    )
    publish = ToolCall(
        id="publish", name="artifact_publish", arguments={"path": req.path}
    )
    finish = ToolCall(
        id="finish",
        name="task_update",
        arguments={"task_id": task.id, "status": "completed"},
    )
    calls = [write, publish, finish] if req.publish else [write, finish]
    registry, _ = fake_registry(
        [
            model_response(content="完成", tool_calls=tuple(calls)),
            model_response(content="结束"),
        ]
    )
    runtime = AgentRuntime(
        registry,
        env.registry,
        provider="fake",
        checkpoint_store=env.checkpoints,
        task_context_provider=TaskContextProvider(env.tasks),
    )
    result = await runtime.run(
        "核对汇总表" if goal else "继续",
        delivery_requirement=goal,
        conversation_id=task.owner_conversation_id,
    )
    assert all(c.result.success for c in result.tool_calls), result.tool_calls
    assert result.verification.status == "satisfied", result.verification
    task = await env.tasks.get(task.id)
    assert task.status == TaskStatus.COMPLETED
    assert task.verified_run_id == result.run_id
    assert task.verified_version == result.verification.file_version
    return task


async def new_task(env, owner):
    task = await env.tasks.create(title=f"private-{owner}", owner_conversation_id=owner)
    return await env.tasks.plan_accept(task.id)


@pytest.fixture
async def weekly(tmp_path):
    env = await setup(tmp_path)
    (env.root / "orders.csv").write_bytes(b"amount\n1\n2\n")
    total = await accept(env, await new_task(env, "math"), "合计=3", goal=CSV)
    draft = await env.deps.revise(
        ref(await new_task(env, "writer")),
        path="weekly.md",
        publish=True,
        exact_content=DRAFT,
    )
    env.draft = await env.deps.grant(ref(total), ref(draft))
    env.total = await env.tasks.get(total.id)
    env.other = await new_task(env, "unrelated")
    return env


async def snapshot(env, task):
    record = await env.records.get(task.verified_artifact_id)
    return (await env.service.readback(record)).content


async def test_source_revision_propagates_across_runs_and_restart(weekly, tmp_path):
    env = weekly
    draft = await accept(env, env.draft, DRAFT)
    previous = env.total
    assert draft.dependencies[0].version == previous.verified_version
    assert draft.dependencies[0].input_version == previous.delivery.input_version
    assert await env.tasks.resolve(previous.id, owner_conversation_id="writer") is None
    assert await env.tasks.resolve(draft.id, owner_conversation_id="math") is None
    restored = await setup(tmp_path)
    (env.root / "orders.csv").write_bytes(b"amount\n1\n4\n")
    revised, current = await restored.deps.review(ref(previous))
    stale = await restored.tasks.get(draft.id)
    assert current and current != previous.delivery.input_version
    for task in (revised, stale):
        assert task.review_required and task.status == TaskStatus.ACTIVE
        assert not task.verified_artifact_id and not task.verified_run_id
    assert await restored.tasks.get(env.other.id) == env.other
    assert await snapshot(restored, previous) == "合计=3".encode()
    assert await snapshot(restored, draft) == DRAFT.encode()
    with pytest.raises(ValueError, match="确认当前输入版本"):
        await restored.deps.revise(
            ref(revised),
            publish=True,
            expected_input_version=previous.delivery.input_version,
        )
    total = await restored.deps.revise(
        ref(revised), publish=True, expected_input_version=current
    )
    total = await accept(restored, total, "合计=5")
    with pytest.raises(ValueError, match="重新授权"):
        await restored.deps.revise(ref(stale), publish=True, exact_content="新版 5")
    approved = await restored.deps.grant(ref(total), ref(stale))
    assert approved.review_required
    updated = await restored.deps.revise(
        ref(approved), publish=True, exact_content="新版 5"
    )
    await accept(restored, updated, "新版 5")
    assert await snapshot(restored, draft) == DRAFT.encode()
    assert await restored.tasks.get(env.other.id) == env.other


def session(env, task):
    return DeliverySession(
        run_id="late",
        conversation_id=task.owner_conversation_id,
        root=env.root,
        frozen=task.delivery,
        artifacts=env.service,
        checkpoints=None,
        enforce=True,
        enforce_tasks=True,
        plan=False,
    )


async def try_late(env, task, *, deleted=False):
    old = session(env, task)
    token = current_delivery.set(old)
    try:
        call = ToolCall(
            id="late",
            name="write_file",
            arguments={"path": "weekly.md", "content": DRAFT},
        )
        ctx = ToolExecutionContext(
            tool_call=call,
            run_id=old.run_id,
            conversation_id=old.conversation_id,
        )
        with pytest.raises(ToolNotApplied):
            await env.writer.execute_with_context(call.arguments, ctx)
        with pytest.raises(ToolNotApplied):
            await env.service.publish_file(
                path="weekly.md", run_id=old.run_id, conversation_id=old.conversation_id
            )
        with pytest.raises(KeyError if deleted else ValueError):
            await env.tasks.apply_patch(
                task.id,
                TaskPatch(status=TaskStatus.COMPLETED),
                owner_conversation_id=task.owner_conversation_id,
            )
        assert not await env.records.list(run_id=old.run_id)
    finally:
        current_delivery.reset(token)


async def test_reorder_zero_recalculation_and_stale_commit_rejected(
    weekly, monkeypatch
):
    env = weekly
    old = await accept(env, env.draft, DRAFT)

    def forbidden(*args):
        pytest.fail("不应重算合计")

    monkeypatch.setattr("app.verification.csv_sum._total", forbidden)
    current = await env.deps.revise(ref(old), publish=True, exact_content=REORDERED)
    assert current.delivery.binding != old.delivery.binding
    assert current.status is TaskStatus.ACTIVE
    await try_late(env, old)
    done = await accept(env, current, REORDERED)
    await try_late(env, old)
    assert (env.root / "weekly.md").read_text(encoding="utf-8") == REORDERED
    assert await snapshot(env, old) == DRAFT.encode()
    assert await snapshot(env, done) == REORDERED.encode()
    assert await env.tasks.get(env.total.id) == env.total
    assert await env.tasks.get(env.other.id) == env.other


async def test_no_grant_reuse_after_revocation_or_deletion(weekly):
    env = weekly
    old = await accept(env, env.draft, DRAFT)
    revoked = await env.deps.revoke(ref(old), old.dependencies[0].grant_id)
    assert revoked.review_required and revoked.dependencies[0].revoked
    await try_late(env, old)
    with pytest.raises(ValueError, match="重新授权"):
        await env.deps.revise(ref(revoked), publish=True, exact_content=REORDERED)
    authorized = await env.deps.grant(ref(env.total), ref(revoked))
    assert authorized.dependencies[0].grant_id != old.dependencies[0].grant_id
    ready = await env.deps.revise(
        ref(authorized), publish=True, exact_content=REORDERED
    )
    assert await env.tasks.delete(env.total.id)
    assert (await env.tasks.get(ready.id)).review_required
    await try_late(env, ready)


async def test_reverse_edge_cycle_ownership_and_stale_desktop_confirmation(weekly):
    env = weekly
    with pytest.raises(ValueError, match="循环"):
        await env.deps.grant(ref(env.draft), ref(env.total))
    with pytest.raises(KeyError):
        await env.deps.grant(
            ref(env.total).model_copy(update={"conversation_id": "writer"}),
            ref(env.draft),
        )
    with pytest.raises(ValueError, match="版本已改变"):
        await env.deps.revise(
            ref(env.draft).model_copy(update={"expected_revision": 1}),
            publish=True,
            exact_content=DRAFT,
        )
    with pytest.raises(ValueError):
        await env.tasks.apply_patch(
            env.draft.id, TaskPatch(status=TaskStatus.COMPLETED)
        )
    assert await env.tasks.get(env.draft.id) == env.draft


async def test_missed_source_change_checked_before_consumer_publish(weekly):
    env = weekly
    (env.root / "weekly.md").write_text(DRAFT, encoding="utf-8")
    (env.root / "orders.csv").write_bytes(b"amount\n1\n4\n")
    await try_late(env, env.draft)
    assert (await env.tasks.get(env.total.id)).review_required
    assert (await env.tasks.get(env.draft.id)).review_required


async def test_desktop_rpc_requires_explicit_user_confirmation(weekly):
    env = weekly
    dispatcher = RpcDispatcher()
    register(dispatcher)
    ctx = SimpleNamespace(
        connection=SimpleNamespace(desktop_session=None, is_closed=False),
        application=SimpleNamespace(task_store=env.tasks),
    )
    args = {"target": ref(env.total).model_dump(), "confirmed": True}
    method = "task.dependencies.review"
    with pytest.raises(JsonRpcError):
        await dispatcher.dispatch(method, args, ctx)
    ctx.connection.desktop_session = "local"
    for malformed in (False, "true", 1):
        with pytest.raises(JsonRpcError):
            await dispatcher.dispatch(method, {**args, "confirmed": malformed}, ctx)
    result = await dispatcher.dispatch(method, args, ctx)
    assert result["observed_input_version"] == env.total.delivery.input_version
    assert result["task"] == env.total


async def test_revoke_while_copy_is_staged_leaves_no_receipt(weekly, monkeypatch):
    env = weekly
    draft = env.draft
    old = session(env, draft)
    prior_readback = env.service.readback

    async def readback(record, **kwargs):
        candidate = await prior_readback(record, **kwargs)
        if record.run_id == old.run_id:
            await env.deps.revoke(ref(draft), draft.dependencies[0].grant_id)
        return candidate

    monkeypatch.setattr(env.service, "readback", readback)
    token = current_delivery.set(old)
    try:
        call = ToolCall(
            id="write",
            name="write_file",
            arguments={"path": "weekly.md", "content": DRAFT},
        )
        ctx = ToolExecutionContext(
            tool_call=call, run_id=old.run_id, conversation_id=old.conversation_id
        )
        await env.writer.execute_with_context(call.arguments, ctx)
        old.record_write(ctx, True)
        before = set(env.service.managed_dir.iterdir())
        with pytest.raises(ToolNotApplied):
            await env.service.publish_file(
                path="weekly.md", run_id=old.run_id, conversation_id=old.conversation_id
            )
        assert not await env.records.list(run_id=old.run_id)
        assert set(env.service.managed_dir.iterdir()) == before
        assert (await env.tasks.get(draft.id)).review_required
    finally:
        current_delivery.reset(token)


async def test_transitive_invalidation_and_restart_repair(weekly, tmp_path):
    env = weekly
    draft = await accept(env, env.draft, DRAFT)
    summary = await env.deps.revise(
        ref(await new_task(env, "summary")),
        path="summary.md",
        publish=True,
        exact_content="摘要 3",
    )
    summary = await env.deps.grant(ref(draft), ref(summary))
    finished = await accept(env, summary, "摘要 3")
    (env.root / "orders.csv").write_bytes(b"amount\n1\n4\n")
    await env.deps.review(ref(env.total))
    assert (await env.tasks.get(finished.id)).review_required
    # 模拟进程在写完前两条任务后退出，最后一条任务文件仍为旧凭证。
    await env.tasks._write(finished)
    restored = await setup(tmp_path)
    stale = await restored.tasks.get(finished.id)
    assert stale.review_required and not stale.verified_version
    assert await snapshot(restored, finished) == "摘要 3".encode()
    await restored.tasks.initialize()
    assert await restored.tasks.get(finished.id) == stale
    assert await restored.tasks.get(env.other.id) == env.other


async def test_two_users_confirm_same_revision_and_original_cannot_republish(weekly):
    env = weekly
    draft = env.draft
    results = await asyncio.gather(
        env.deps.revise(ref(draft), publish=False, exact_content="甲"),
        env.deps.revise(ref(draft), publish=False, exact_content="乙"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ValueError) for r in results) == 1
    current = await env.tasks.get(draft.id)
    with pytest.raises(ValueError, match="禁止发布"):
        await env.deps.revise(ref(current), publish=True, exact_content=DRAFT)
    with pytest.raises(ToolNotApplied):
        call = ToolCall(
            id="write",
            name="write_file",
            arguments={"path": "weekly.md", "content": "过期"},
        )
        await env.writer.execute_with_context(
            call.arguments,
            ToolExecutionContext(
                tool_call=call,
                run_id="unrelated",
                conversation_id="writer",
            ),
        )
    done = await accept(env, current, current.delivery.requirement.exact_content)
    assert not done.verified_artifact_id


async def test_lost_approval_suppresses_success_claim_even_when_bytes_match(weekly):
    env = weekly
    old = await accept(env, env.draft, DRAFT)
    session_before = session(env, old)
    session_before.run_id = old.verified_run_id
    receipt = await env.records.get(old.verified_artifact_id)
    session_before.writes.add((receipt.sha256, old.verified_version))
    await env.deps.revise(ref(old), publish=True, exact_content=REORDERED)
    assert (await session_before.verify()).status == "satisfied"
    token = current_delivery.set(session_before)
    try:
        answer = Message(role=MessageRole.ASSISTANT, content="已确认旧稿")
        final = await finalize_delivery(
            session_before,
            AgentResult(
                run_id=session_before.run_id,
                final_message=answer,
                messages=(answer,),
                stop_reason=AgentStopReason.FINAL_ANSWER,
            ),
            0,
        )
        assert final.verification.status == "unknown"
        assert final.verification.checks[-1].name == "dependencies"
        assert not final.learnable and "已确认旧稿" not in final.content
    finally:
        current_delivery.reset(token)


async def test_context_only_shares_authorized_reference(weekly):
    env = weekly
    provider = TaskContextProvider(env.tasks)
    ordinary = await provider.message_for("writer")
    assert env.total.verified_artifact_id not in ordinary.content
    token = current_delivery.set(session(env, env.draft))
    try:
        message = await provider.message_for("writer")
        other = await provider.message_for("unrelated")
        assert env.total.verified_artifact_id not in other.content
    finally:
        current_delivery.reset(token)
    assert env.total.verified_artifact_id in message.content
    assert env.total.verified_version in message.content
    assert "private-math" not in message.content
    assert "orders.csv" not in message.content
    assert env.draft.dependencies[0].grant_id not in message.content
    await env.deps.revoke(ref(env.draft), env.draft.dependencies[0].grant_id)
    message = await provider.message_for("writer")
    assert env.total.verified_artifact_id not in message.content
    assert "review_required" in message.content


async def test_model_cannot_mint_grants_or_see_producer_private_data(weekly):
    env = weekly
    assert not any("dependencies" in name for name in env.registry.names())

    async def call(name, **args):
        tool = env.registry.get(name)
        return await tool.execute_with_context(
            args,
            ToolExecutionContext(
                tool_call=ToolCall(id="model", name=name, arguments=args),
                run_id="unapproved",
                conversation_id="writer",
            ),
        )

    grant = env.draft.dependencies[0].model_dump()
    with pytest.raises(ValueError):
        await call("task_create", title="forged", dependencies=[grant])
    with pytest.raises(ValueError):
        await call(
            "task_update", task_id=env.draft.id, status="active", dependencies=[]
        )
    with pytest.raises(KeyError):
        await call("task_get", task_id=env.total.id)
    private = await call("task_get", task_id=env.draft.id)
    assert "dependencies" not in private and "delivery" not in private
    with pytest.raises(ToolNotApplied):
        await env.writer.execute({"path": "weekly.md", "content": "旧稿"})
    assert await env.tasks.get(env.draft.id) == env.draft


async def test_deleted_consumer_cannot_overwrite_reused_path(weekly):
    env = weekly
    prior = await accept(env, env.draft, DRAFT)
    await env.tasks.delete_for_conversation("writer")
    await try_late(env, prior, deleted=True)
    replacement = await env.deps.revise(
        ref(await new_task(env, "new-writer")),
        path="weekly.md",
        publish=True,
        exact_content=REORDERED,
    )
    await accept(env, replacement, REORDERED)
    await try_late(env, prior, deleted=True)
    assert (env.root / "weekly.md").read_bytes() == REORDERED.encode()


async def test_reviewing_draft_detects_new_source_and_hides_reference(weekly):
    env = weekly
    old = await accept(env, env.draft, DRAFT)
    (env.root / "orders.csv").write_bytes(b"amount\n1\n4\n")
    revised, observed = await env.deps.review(ref(old))
    assert observed is None
    assert revised.review_required and not revised.verified_run_id
    assert (await env.tasks.get(env.total.id)).review_required
    assert await snapshot(env, env.total) == "合计=3".encode()
    assert await snapshot(env, old) == DRAFT.encode()


async def test_desktop_grant_revise_revoke_flow_and_output_conflicts(weekly):
    env = weekly
    dispatcher = RpcDispatcher()
    register(dispatcher)
    ctx = SimpleNamespace(
        connection=SimpleNamespace(desktop_session="verified", is_closed=False),
        application=SimpleNamespace(task_store=env.tasks),
    )

    async def rpc(method, **params):
        response = await dispatcher.dispatch(
            f"task.dependencies.{method}", {"confirmed": True, **params}, ctx
        )
        return response["task"]

    def target(task):
        return ref(task).model_dump()

    with pytest.raises(JsonRpcError):
        await rpc(
            "revise",
            target=target(env.other),
            path="sum.md",
            publish=True,
            exact_content="错误输出",
        )
    first = await rpc(
        "revise",
        target=target(env.other),
        path="memo.md",
        publish=True,
        exact_content="摘要",
    )
    permitted = await rpc("grant", producer=target(env.total), consumer=target(first))
    assert permitted.dependencies[0].artifact_id == env.total.verified_artifact_id
    denied = await rpc(
        "revoke",
        consumer=target(permitted),
        grant_id=permitted.dependencies[0].grant_id,
    )
    assert denied.review_required and denied.dependencies[0].revoked
    collision = await env.deps.revise(
        ref(await new_task(env, "bad-path")),
        path="orders.csv",
        publish=True,
        exact_content="错误输出",
    )
    with pytest.raises(ValueError, match="不能覆盖"):
        await env.deps.grant(ref(env.total), ref(collision))
    assert (env.root / "orders.csv").read_bytes() == b"amount\n1\n2\n"


async def test_desktop_revise_then_continue_uses_real_application(
    tmp_path, monkeypatch
):
    """模拟桌面发出的 RPC 序列，只有模型答案和外部环境清理被替代。"""
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    monkeypatch.delenv("TASKMIND_SUBAGENTS", raising=False)
    monkeypatch.delenv("TASKMIND_FUSION_MEMORY", raising=False)
    monkeypatch.setattr("app.sandbox.windows.recover_orphaned_sessions", lambda: {})
    registry, adapter = fake_registry([])
    app = _app(tmp_path, registry)
    dispatcher = build_dispatcher()
    ctx = SimpleNamespace(
        application=app,
        connection=SimpleNamespace(desktop_session="local", is_closed=False),
    )
    (tmp_path / "orders.csv").write_bytes(b"amount\n1\n2\n")

    async def rpc(method, **params):
        return await dispatcher.dispatch(method, params, ctx)

    def queue(*calls):
        adapter.responses.extend(
            [
                model_response(content=None, tool_calls=calls),
                model_response(content="已完成"),
            ]
        )

    async def plan(name):
        cid = (await rpc("conversation.create", title=name))["conversation"].id
        queue(
            ToolCall(
                id="create",
                name="task_create",
                arguments={
                    "title": name,
                    "goal": name,
                    "steps": [{"title": "交付"}],
                },
            )
        )
        response = await rpc(
            "conversation.send",
            conversation_id=cid,
            mode="plan",
            content=name,
        )
        assert response["plan_task_id"], response["result"]
        return (await rpc("task.get", task_id=response["plan_task_id"]))["task"]

    async def send(task, content, *, initial_csv=False):
        requested = CSV if initial_csv else task.delivery.requirement
        path = requested.path
        queue(
            ToolCall(
                id="write",
                name="write_file",
                arguments={"path": path, "content": content},
            ),
            ToolCall(id="publish", name="artifact_publish", arguments={"path": path}),
            ToolCall(
                id="finish",
                name="task_update",
                arguments={
                    "task_id": "current",
                    "step_id": task.steps[0].id,
                    "step_status": "done",
                    "step_note": "已按要求发布",
                    "status": "completed",
                },
            ),
        )
        start = len(adapter.requests)
        # 桌面仅在普通模式提供 CSV 授权。后续“继续”不再提交任何文件参数。
        params = (
            {
                "content": "汇总 orders.csv 的 amount 列，生成 sum.md 并发布。",
                "delivery_requirement": CSV.model_dump(mode="json"),
            }
            if initial_csv
            else {"content": "继续", "input_id": str(uuid4())}
        )
        answer = await rpc(
            "conversation.send",
            conversation_id=task.owner_conversation_id,
            mode="normal",
            **params,
        )
        result = answer["result"]
        assert result.ok and result.verification.status == "satisfied", result
        messages = {
            m.name: m.content for m in adapter.requests[start].messages if m.name
        }
        requirement = json.loads(messages["taskmind_delivery_requirement"])
        assert requirement == requested.model_dump(mode="json", exclude_none=True)
        done = (await rpc("task.get", task_id=task.id))["task"]
        assert done.status == "completed" and done.verified_run_id == result.run_id
        return done, messages["taskmind_active_task"]

    async def revise(task, content):
        return (
            await rpc(
                "task.dependencies.revise",
                target=ref(task).model_dump(),
                confirmed=True,
                path="weekly.md",
                exact_content=content,
                publish=True,
            )
        )["task"]

    await app.start()
    try:
        planned = await plan("汇总金额")
        await rpc("task.plan_accept", task_id=planned.id)
        total, _ = await send(planned, "合计=3", initial_csv=True)

        def forbidden(*args):
            pytest.fail("写作任务不得重新测算")

        monkeypatch.setattr("app.verification.csv_sum._total", forbidden)
        draft = await revise(await plan("撰写周报"), DRAFT)
        linked = (
            await rpc(
                "task.dependencies.grant",
                confirmed=True,
                producer=ref(total).model_dump(),
                consumer=ref(draft).model_dump(),
            )
        )["task"]
        await rpc("task.plan_accept", task_id=linked.id)
        initial, context = await send(linked, DRAFT)
        assert total.verified_artifact_id in context
        revoked = (
            await rpc(
                "task.dependencies.revoke",
                confirmed=True,
                consumer=ref(initial).model_dump(),
                grant_id=initial.dependencies[0].grant_id,
            )
        )["task"]
        source = (await rpc("task.get", task_id=total.id))["task"]
        pending = (
            await rpc(
                "task.dependencies.grant",
                confirmed=True,
                producer=ref(source).model_dump(),
                consumer=ref(revoked).model_dump(),
            )
        )["task"]
        assert pending.review_required and pending.status == "active"
        updated = await revise(pending, REORDERED)
        assert not updated.review_required
        final, context = await send(updated, REORDERED)
        assert total.verified_artifact_id in context and "orders.csv" not in context
        assert initial.verified_artifact_id != final.verified_artifact_id
        assert (tmp_path / "weekly.md").read_bytes() == REORDERED.encode()
    finally:
        await app.close()
