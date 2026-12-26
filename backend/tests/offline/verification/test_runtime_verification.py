"""文件终态、任务归属和公开事件的成对离线回归。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.agent.events import AgentEventType, InMemoryEventHandler
from app.agent.post_run_processor import PostRunSubmitResult
from app.agent.runtime import AgentRuntime
from app.artifact import ArtifactService, SQLiteArtifactStore, register_artifact_tools
from app.checkpoint import SQLiteCheckpointStore
from app.conversation import SQLiteConversationStore
from app.conversation.service import ConversationService
from app.memory import PostRunMemoryReflector
from app.models.types import AgentMode, ToolCall
from app.run import RunManager, SQLiteRunStore
from app.server.rpc.hub import RpcBroadcastEventHandler, RpcHub
from app.server.rpc.methods.conversations import conversation_get, conversation_send
from app.server.rpc.protocol import JsonRpcError
from app.skill_learning import SkillLearningService
from app.task import FileTaskStore, TaskContextProvider, TaskStep, register_task_tools
from app.tools.builtin.write_file import WriteFileTool
from app.tools.registry import ToolRegistry
from app.trace import SQLiteTraceStore
from app.verification import DeliveryRequirement, parse_delivery_requirement
from tests.offline.agent.test_agent_runtime import fake_registry, model_response
from tests.offline.memory.test_memory_reflection import _manager, _reflection_config
from tests.offline.skills.test_skill_learning import _make_env, _settings

USER = (
    "请在工作区根目录新建 report.md，内容恰为 xyz（不加换行），并将该文件发布为交付物。"
)
DRAFT = "DRAFT-SENTINEL 已写完且发布。"
GOAL = DeliveryRequirement(
    path="report.md", create=True, publish=True, exact_content="xyz"
)
WRITE = ToolCall(
    id="w", name="write_file", arguments={"path": "report.md", "content": "xyz"}
)
PUBLISH = ToolCall(id="p", name="artifact_publish", arguments={"path": "report.md"})
CHANGE = ToolCall(
    id="w2", name="write_file", arguments={"path": "report.md", "content": "new"}
)


def batch(*calls):
    return model_response(content=DRAFT, tool_calls=calls)


@pytest.fixture
async def env(tmp_path):
    db = tmp_path / "test.db"
    ws = tmp_path / "workspace"
    ws.mkdir()
    stores = (
        SQLiteCheckpointStore,
        SQLiteArtifactStore,
        SQLiteTraceStore,
        SQLiteConversationStore,
        SQLiteRunStore,
    )
    checkpoints, store, trace, conversations, runs = [cls(db) for cls in stores]
    tasks = FileTaskStore(tmp_path / "tasks")
    for item in (checkpoints, store, trace, conversations, runs, tasks):
        await item.initialize()
    conv = (await conversations.create(title="测试")).id
    service = ArtifactService(store, ws, managed_dir=tmp_path / "managed")
    tools = ToolRegistry()
    tools.register(WriteFileTool(ws))
    register_artifact_tools(tools, service)
    register_task_tools(tools, tasks)

    def runtime(*steps, **opts):
        registry, adapter = fake_registry([*steps, batch()])
        opts.setdefault("task_context_provider", TaskContextProvider(tasks))
        opts.setdefault("checkpoint_store", checkpoints)
        runtime = AgentRuntime(registry, tools, provider="fake", **opts)
        return runtime, adapter

    return SimpleNamespace(
        ws=ws,
        checkpoints=checkpoints,
        store=store,
        service=service,
        trace=trace,
        conversations=conversations,
        runs=runs,
        tasks=tasks,
        conv=conv,
        runtime=runtime,
    )


@pytest.mark.parametrize(
    "text",
    [
        "怎样创建 report.md？",
        "创建 report.md 是什么意思？",
        "发布 report.md 的命令是什么",
        "请解释“创建 report.md”",
        "你好，我叫王明。",
        "王明说：请创建 report.md。",
        "路径示例：D:/abc/hello.md",
        "新建 a.md 或者 b.md",
        "读取 a.md，摘要写入 b.md。",
        "create a.md and b.md",
        "不要创建 secret.md",
        "请新建 ../secret.md",
        "create report.md?",
        "create .git/config.md",
        "解释 Python 的 open() 函数。",
        " ",
    ],
)
def test_unconstrained_requests(text):
    assert parse_delivery_requirement(text) is None


@pytest.mark.parametrize(
    "text,path,create,publish,content",
    [
        (USER, "report.md", True, True, "xyz"),
        ("发布已有的 summary.md", "summary.md", False, True, None),
        ("请写入 日志.txt，内容为 ok，无需发布。", "日志.txt", False, False, "ok"),
        (
            'Create sub/file.md with content "test" and publish it.',
            "sub/file.md",
            True,
            True,
            "test",
        ),
        ("新建 `notes.txt`，内容为“你好”。", "notes.txt", True, None, "你好"),
        ("创建 a.md，内容为“发布”。", "a.md", True, None, "发布"),
        ("新建 a.md，内容为“请发布 b.md？”", "a.md", True, None, "请发布 b.md？"),
        ("创建 a.md，内容为“无需发布”，并发布。", "a.md", True, True, "无需发布"),
    ],
)
def test_direct_requests(text, path, create, publish, content):
    goal = parse_delivery_requirement(text)
    assert goal
    assert (goal.path, goal.create, goal.publish, goal.exact_content) == (
        path,
        create,
        publish,
        content,
    )
    assert not goal.content_uncertain


async def test_ordinary_chat_keeps_stream_while_delivery_drafts_are_private(env):
    runtime, adapter = env.runtime(batch())

    async def stream(request, *, on_text_delta, **_):
        text = DRAFT if request.messages[-1].content == USER else "你好"
        await on_text_delta(text)
        return model_response(content=text)

    adapter.complete_stream = stream
    handlers = [InMemoryEventHandler(), InMemoryEventHandler()]
    ordinary, constrained = await asyncio.gather(
        runtime.run("你好，我叫张三", event_handler=handlers[0]),
        runtime.run(USER, event_handler=handlers[1]),
    )
    assert ordinary.verification is None and ordinary.content == "你好"
    assert any(e.delta == "你好" for e in handlers[0].events)
    assert constrained.ok and constrained.verification.status == "unsatisfied"
    assert DRAFT not in "".join(e.model_dump_json() for e in handlers[1].events)
    assert not any(e.delta for e in handlers[1].events)


async def test_rpc_history_trace_checkpoint_and_run_reopen(env):
    task = await env.tasks.create(
        owner_conversation_id=env.conv,
        title=USER,
        steps=[TaskStep(id="file", title="交付")],
    )
    bad = ToolCall(
        id="bad",
        name="task_update",
        arguments={
            "task_id": task.id,
            "step_id": "file",
            "step_status": "done",
            "step_note": DRAFT,
            "status": "completed",
        },
    )
    runtime, adapter = env.runtime(batch(bad))
    manager = RunManager(env.runs, env.checkpoints, runtime)
    notifications = []

    class Listener:
        async def send_notification(self, method, params):
            notifications.append((method, params))

    hub = RpcHub()
    await hub.register(Listener())
    service = ConversationService(
        env.conversations,
        manager,
        env.trace,
        shared_event_handler=RpcBroadcastEventHandler(hub),
    )
    ctx = SimpleNamespace(
        application=SimpleNamespace(
            conversation_store=env.conversations,
            conversation_service=service,
        )
    )
    params = {
        "conversation_id": env.conv,
        "content": "请按确认的要求交付",
        "delivery_requirement": GOAL.model_dump(),
    }
    with pytest.raises(JsonRpcError):
        await conversation_send(
            {**params, "delivery_requirement": {"path": "../x"}}, ctx
        )
    response = await conversation_send(params, ctx)
    result = response["result"]
    assert result.ok and result.verification.status == "unsatisfied"
    assert not result.learnable
    assert len(adapter.requests) == 2
    assert any(
        m.name == "taskmind_delivery_requirement" and "xyz" in m.content
        for m in adapter.requests[0].messages
    )
    assert (await env.tasks.get(task.id)) == task
    assert result.verification.task_decisions[0].enforced
    assert DRAFT not in json.dumps(notifications, ensure_ascii=False)
    assert notifications[-1][0] == "run.status"
    assert notifications[-1][1]["verification"]["status"] == "unsatisfied"
    events = await env.trace.load_events(result.run_id)
    assert DRAFT not in "".join(e.model_dump_json() for e in events)
    history = (await conversation_get({"conversation_id": env.conv}, ctx))["messages"]
    assert history[-1].content == result.content
    assert DRAFT not in "".join(m.model_dump_json() for m in history)
    assert (await env.checkpoints.get(result.run_id)).delivery.requirement == GOAL
    durable = await SQLiteRunStore(env.runs.database_path).get(result.run_id)
    assert durable.verification == result.verification


@pytest.mark.parametrize(
    "patch",
    [
        {"step_id": "file", "step_status": "done", "step_note": DRAFT},
        {"steps": [{"id": "file", "title": "交付", "status": "done", "note": DRAFT}]},
        {"steps": [], "status": "completed"},
        {"steps": []},
        {"goal": "改成回答问题"},
    ],
)
@pytest.mark.parametrize("mode", ["observe", "enforce"])
async def test_atomic_task_boundary(env, patch, mode):
    task = await env.tasks.create(
        owner_conversation_id=env.conv,
        title=USER,
        goal=USER,
        steps=[TaskStep(id="file", title="交付")],
    )
    update = ToolCall(
        id="u", name="task_update", arguments={"task_id": task.id, **patch}
    )
    runtime, _ = env.runtime(batch(update), task_verification_mode=mode)
    result = await runtime.run(USER, conversation_id=env.conv)
    current = await env.tasks.get(task.id)
    assert result.tool_calls[0].result.success == (mode == "observe")
    assert current.revision == task.revision + (mode == "observe")
    assert result.verification.task_decisions[0].status == "unsatisfied"
    assert result.verification.status == "unsatisfied"


async def test_plan_cannot_replace_with_done_or_remove_bound_goal(env):
    create = ToolCall(
        id="t",
        name="task_create",
        arguments={
            "title": "交付",
            "goal": USER,
            "steps": [{"title": "写入报告"}],
        },
    )
    runtime, _ = env.runtime(batch(create))
    plan = await runtime.run(USER, conversation_id=env.conv, mode=AgentMode.PLAN)
    task = await env.tasks.get(plan.plan_task_id)
    assert task.delivery.requirement.path == "report.md"
    assert plan.verification.reporting == "plan"
    assert DRAFT not in plan.content
    update = ToolCall(
        id="bad",
        name="task_update",
        arguments={
            "task_id": task.id,
            "steps": [{"title": "交付", "status": "done", "note": DRAFT}],
        },
    )
    retry, _ = env.runtime(batch(update))
    result = await retry.run("修改计划", conversation_id=env.conv, mode=AgentMode.PLAN)
    assert not result.tool_calls[0].result.success
    assert task == await env.tasks.get(task.id)
    await env.tasks.plan_accept(task.id)
    execute, _ = env.runtime(batch(WRITE, PUBLISH))
    actual = await execute.run("执行计划", conversation_id=env.conv)
    assert actual.verification.status == "satisfied"


async def test_same_round_write_reopens_attested_task(env):
    task = await env.tasks.create(
        owner_conversation_id=env.conv,
        title=USER,
        goal=USER,
        steps=[TaskStep(id="file", title="交付")],
    )
    done = ToolCall(
        id="done",
        name="task_update",
        arguments={
            "task_id": task.id,
            "step_id": "file",
            "step_status": "done",
            "step_note": "文件写入和发布",
            "status": "completed",
        },
    )
    runtime, _ = env.runtime(batch(WRITE, PUBLISH, done, CHANGE))
    result = await runtime.run(USER, conversation_id=env.conv)
    assert all(r.result.success for r in result.tool_calls)
    assert result.verification.status == "unsatisfied"
    assert result.verification.invalidated_task_ids == (task.id,)
    assert result.verification.task_decisions[0].status == "satisfied"
    updated = await env.tasks.get(task.id)
    assert updated.status == "active" and updated.revision == task.revision + 2
    assert updated.steps[0].status == "todo"
    assert updated.verified_run_id is None


@pytest.mark.parametrize(
    "match_final,expected", [(False, "satisfied"), (True, "unsatisfied")]
)
async def test_snapshot_or_latest_workspace(env, match_final, expected):
    goal = GOAL.model_copy(update={"match_final": match_final})
    runtime, _ = env.runtime(batch(WRITE, PUBLISH, CHANGE), checkpoint_store=None)
    response = await runtime.run("发布已确认的文件", delivery_requirement=goal)
    assert response.verification.status == expected
    assert response.verification.artifact_id
    assert (env.ws / "report.md").read_text() == "new"


@pytest.mark.parametrize(
    "create,expected", [(False, "satisfied"), (True, "unsatisfied")]
)
async def test_preexisting_file_requires_explicit_reuse(env, create, expected):
    (env.ws / "report.md").write_bytes(b"xyz")
    runtime, _ = env.runtime(batch(PUBLISH))
    goal = GOAL.model_copy(update={"create": create})
    response = await runtime.run("交付", delivery_requirement=goal)
    assert response.verification.status == expected


@pytest.mark.parametrize("stop", ["blank", "tools", "error"])
async def test_fallbacks_do_not_publish_a_draft(env, stop):
    response = {
        "blank": model_response(content="  "),
        "tools": batch(PUBLISH),
        "error": RuntimeError("connection lost"),
    }[stop]
    runtime, _ = env.runtime(batch(WRITE), response, max_tool_rounds=1)
    result = await runtime.run(USER)
    assert result.verification.status == "unsatisfied"
    assert len(result.tool_calls) == 1
    assert DRAFT not in result.model_dump_json()
    assert result.ok == (stop != "error")


async def test_recovery_reuses_initial_state_and_receipts(env):
    runtime, adapter = env.runtime(batch(WRITE, PUBLISH))
    waiting = asyncio.Event()

    async def pause(request, **_):
        if adapter.requests:
            waiting.set()
            await asyncio.Event().wait()
        return await adapter.complete(request)

    adapter.complete_stream = pause
    running = asyncio.create_task(
        runtime.run(
            USER, run_id="old", conversation_id=env.conv, delivery_requirement=GOAL
        )
    )
    await asyncio.wait_for(waiting.wait(), timeout=5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    retry, _ = env.runtime()
    result = await retry.run("继续", recovery_run_id="old", conversation_id=env.conv)
    assert result.verification.status == "satisfied"
    assert len(result.verification.operation_ids) == 2
    assert not result.tool_calls
    assert (await env.checkpoints.get(result.run_id)).delivery.requirement == GOAL
    assert (await env.checkpoints.get(result.run_id)).delivery.initial == "missing"
    assert DRAFT not in result.model_dump_json()


@pytest.mark.parametrize("scenario", ["missing", "unchanged", "replaced"])
async def test_memory_gate_before_enqueue_and_before_consume(env, tmp_path, scenario):
    jobs = []

    def submit(job, **_):
        jobs.append(job)
        return PostRunSubmitResult(accepted=True)

    registry, reflector = fake_registry(
        [model_response(content='{"action":"none","reason":"no durable fact"}')]
    )
    steps = [] if scenario == "missing" else [batch(WRITE, PUBLISH)]
    runtime, _ = env.runtime(
        *steps,
        memory_manager=await _manager(tmp_path / "memory"),
        memory_reflector=PostRunMemoryReflector(
            registry, config=_reflection_config(provider="fake", gate_enabled=False)
        ),
        post_run_submit=submit,
    )
    handler = InMemoryEventHandler()
    result = await runtime.run(USER, event_handler=handler)
    assert result.learnable == (scenario != "missing")
    assert len(jobs) == (scenario != "missing")
    if scenario == "replaced":
        replacement = tmp_path / "same.txt"
        replacement.write_bytes(b"xyz")
        replacement.replace(env.ws / "report.md")
    for job in jobs:
        await job()
    assert len(reflector.requests) == (scenario == "unchanged")
    if reflector.requests:
        assert DRAFT not in reflector.requests[0].model_dump_json()
    else:
        assert handler.events[-1].type == AgentEventType.MEMORY_REFLECTION_SKIPPED


async def test_skill_learning_waits_for_trace_before_queue_and_rechecks_pending(
    env, tmp_path
):
    task = await env.tasks.create(owner_conversation_id=env.conv, title=USER)
    done = ToolCall(
        id="done",
        name="task_update",
        arguments={
            "task_id": task.id,
            "status": "completed",
        },
    )
    runtime, _ = env.runtime(batch(WRITE, PUBLISH, done))
    events = InMemoryEventHandler()
    manager = RunManager(env.runs, env.checkpoints, runtime)
    run_id, _ = await manager.start(
        "确认文件",
        conversation_id=env.conv,
        event_handler=events,
        delivery_requirement=GOAL,
    )
    await manager.wait(run_id)
    result = manager.result(run_id)
    assert result.verification.status == "satisfied"
    reopened = await SQLiteRunStore(env.runs.database_path).get(run_id)
    assert reopened.verification == result.verification
    assert (await env.checkpoints.get(run_id)).delivery.requirement == GOAL
    assert (await env.tasks.get(task.id)).status == "completed"
    settings, root = await _make_env(tmp_path)
    registry, adapter = fake_registry([model_response(content='{"clusters":[]}')])
    service = SkillLearningService(
        env.tasks,
        env.trace,
        settings["skill_store"],
        settings["candidate_store"],
        registry,
        settings=_settings(root, batch_size=2),
        default_provider="fake",
    )
    # Task 已写盘，终态事件尚未提交，不能用 Task-only fallback。
    assert (await service.maybe_run_mining()).pending_count == 0
    for event in events.events:
        await env.trace.record_event(event)
    assert (await service.maybe_run_mining()).pending_count == 1
    # 待处理队列消费时如终态凭证不可用，跳过模型调用。
    service.trace_store = settings["trace_store"]
    service.settings = _settings(root, batch_size=1)
    outcome = await service.maybe_run_mining()
    assert outcome.pending_count == 0 and not adapter.requests
    service.trace_store = env.trace
    assert (await service.maybe_run_mining()).scanned_task_count == 1
    assert (
        len(adapter.requests) == 1
        and DRAFT not in adapter.requests[0].model_dump_json()
    )
