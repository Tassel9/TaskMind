"""工作区事实接入的离线回归。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest
from pydantic import SecretStr

from app.agent.context_session import RuntimeContextSession
from app.agent.event_stream import EventEmitter
from app.agent.events import AgentEventType, InMemoryEventHandler
from app.agent.memory_post_run import PostRunMemoryCoordinator
from app.agent.post_run_processor import PostRunSubmitResult
from app.agent.result import AgentResult, AgentStopReason
from app.application import Application
from app.memory import (
    MemoryMaintenanceConfig,
    MemoryManager,
    MemoryRecallQueryInputs,
    MemoryReflectionConfig,
    PostRunMemoryReflector,
)
from app.memory.fusion import FusionMemory
from app.models.adapter import ModelAdapter
from app.models.config import ProviderConfig
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle, Message, MessageRole, ModelResponse, ModelUsage
from app.skill_learning import SkillLearningSettings
from app.skills import SkillContextProvider
from app.verification import VerificationReport, VerificationStatus

_TEXT = "项目决定从六月起将覆盖率改为 90%。"
_MSG = Message(role=MessageRole.ASSISTANT, content="已收到。")
_FACT = Message(role=MessageRole.USER, name="taskmind_facts", content="当前为 90%")


def _result(**overrides: object) -> AgentResult:
    return AgentResult(
        run_id="run-1",
        final_message=_MSG,
        messages=(_MSG,),
        stop_reason=AgentStopReason.FINAL_ANSWER,
    ).model_copy(update=overrides)


def _setup(tmp_path: Path, *, submit=None, enabled=True):
    events = InMemoryEventHandler()
    manager = MemoryManager(tmp_path)
    manager.fusion = AsyncMock(spec=FusionMemory)
    manager.fusion.snapshot.return_value = ()
    reflector = PostRunMemoryReflector(
        Mock(spec=ModelAdapterRegistry),
        config=MemoryReflectionConfig(
            _env_file=None,
            enabled=enabled,
            gate_enabled=True,
            provider="offline",
            model="test",
        ),
    )
    reflector.decide = AsyncMock(side_effect=AssertionError("duplicate reflection"))
    coordinator = PostRunMemoryCoordinator(
        manager=manager,
        reflector=reflector,
        maintenance_reflector=None,
        task_context_provider=None,
        submit=submit,
    )
    emitter = EventEmitter(handler=events, run_id="run-1", conversation_id="c1")

    async def schedule(text=_TEXT, result=None, recheck=None):
        await coordinator.schedule(
            result or _result(),
            user_input=text,
            conversation_id="c1",
            emitter=emitter,
            recheck=recheck,
            fusion_snapshot=await coordinator.fusion_snapshot(),
        )
        reflector.decide.assert_not_awaited()
        return events.events

    return manager.fusion, schedule


@pytest.mark.parametrize("count", [0, 2])
async def test_learn_uses_original_text_and_accounts_usage(tmp_path: Path, count: int):
    fusion, schedule = _setup(tmp_path)
    usage = ModelUsage(total_tokens=81)
    fusion.learn.return_value = (count, usage)
    start, done = await schedule()
    fusion.learn.assert_awaited_once_with("run-1", _TEXT, snapshot=())
    assert start.type == AgentEventType.MEMORY_REFLECTION_STARTED
    assert done.type == AgentEventType.MEMORY_REFLECTION_COMPLETED
    assert done.reflection_mutation_applied is bool(count)
    assert done.usage == usage
    assert (done.provider, done.model) == ("offline", "test")


async def test_unavailable_snapshot_skips_write_without_losing_gate(tmp_path: Path):
    fusion, schedule = _setup(tmp_path)
    fusion.snapshot.side_effect = OSError("unavailable")
    (event,) = await schedule()
    assert event.reflection_skip_reason == "fusion_snapshot_unavailable"
    event = (await schedule("谢谢"))[-1]
    assert event.reflection_skip_reason == "gate:smalltalk"
    fusion.learn.assert_not_awaited()


async def test_reverse_completion_preserves_each_run_snapshot(tmp_path: Path):
    submit = Mock(return_value=PostRunSubmitResult(True))
    fusion, schedule = _setup(tmp_path, submit=submit)
    newer = (("结算", "周期", 2),)
    fusion.snapshot.side_effect = [(), newer]
    fusion.learn.return_value = (1, ModelUsage())
    await schedule("项目决定改为每月一次。", result=_result(run_id="slow"))
    await schedule("项目决定改为每周一次。", result=_result(run_id="fast"))
    fusion.learn.assert_not_awaited()
    for invocation in reversed(submit.call_args_list):
        await invocation.args[0]()
    assert fusion.learn.await_args_list == [
        call("fast", "项目决定改为每周一次。", snapshot=newer),
        call("slow", "项目决定改为每月一次。", snapshot=()),
    ]


async def test_learn_failure_reports_usage_without_writing_evidence(tmp_path: Path):
    fusion, schedule = _setup(tmp_path)
    error = ValueError("sensitive source")
    error.usage = ModelUsage(total_tokens=57)
    fusion.learn.side_effect = error
    _, failed = await schedule()
    assert failed.type == AgentEventType.MEMORY_REFLECTION_FAILED
    assert failed.usage == error.usage
    assert failed.reflection_mutation_applied is False
    assert "sensitive source" not in failed.reflection_error
    assert failed.reflection_input_json is None


@pytest.mark.parametrize(
    "text, enabled, result, reason",
    [
        (_TEXT, False, _result(), "disabled"),
        ("谢谢", True, _result(), "gate:smalltalk"),
        (_TEXT, True, _result(recovery_pending=True), "delivery_unverified"),
        (
            _TEXT,
            True,
            _result(stop_reason=AgentStopReason.CANCELLED),
            "stop_reason=cancelled",
        ),
    ],
)
async def test_original_gates(tmp_path: Path, text, enabled, result, reason):
    fusion, schedule = _setup(tmp_path, enabled=enabled)
    (event,) = await schedule(text, result)
    assert event.reflection_skip_reason == reason
    fusion.learn.assert_not_awaited()


async def test_declined_background_job_never_learns(tmp_path: Path):
    submit = Mock(return_value=PostRunSubmitResult(False, "closed"))
    fusion, schedule = _setup(tmp_path, submit=submit)
    (skipped,) = await schedule()
    assert skipped.reflection_skip_reason == "post_run_dropped:closed"
    fusion.learn.assert_not_awaited()


async def test_change_before_job_execution_cancels_learning(tmp_path: Path):
    submit = Mock(return_value=PostRunSubmitResult(True))
    fusion, schedule = _setup(tmp_path, submit=submit)
    verified = VerificationReport(
        status=VerificationStatus.SATISFIED,
        path="a.txt",
        checks=(),
        artifact_id="a",
        file_version="v1",
    )
    recheck = AsyncMock(return_value=verified.model_copy(update={"file_version": "v2"}))
    assert not await schedule(result=_result(verification=verified), recheck=recheck)
    assert submit.call_args.kwargs == {"run_id": "run-1", "conversation_id": "c1"}
    recheck.assert_not_awaited()
    await submit.call_args.args[0]()
    recheck.assert_awaited_once()
    fusion.learn.assert_not_awaited()


async def test_context_refreshes_without_counting_facts_as_skills(tmp_path: Path):
    manager = MemoryManager(tmp_path)
    manager.fusion = AsyncMock(spec=FusionMemory)
    manager.fusion.context.side_effect = [_FACT, None, OSError("unavailable"), _FACT]
    old = Message(role=MessageRole.USER, content="legacy", name="taskmind_memory_index")
    manager.context_messages = AsyncMock(return_value=(old,))
    store = AsyncMock()
    store.catalog.return_value = ()
    session = RuntimeContextSession(
        memory_manager=manager,
        skill_store=store,
        skill_context_provider=SkillContextProvider(max_tokens=128, max_active=1),
        task_context_provider=None,
        recall_query=MemoryRecallQueryInputs(user_message="当前门槛？"),
    )
    for expected in (True, False, False, True):
        result = await session.build(
            conversation_id="c1",
            recovery_checkpoint=None,
            trailing_system_messages=(),
            collect_shared=True,
        )
        assert old in result.messages
        assert (_FACT in result.messages) is expected
        assert _FACT not in result.shared_components.messages
        assert result.active_skill_names == ()
    manager.context_messages.assert_awaited_once()
    assert manager.fusion.context.await_args_list == [call("当前门槛？")] * 4


@pytest.mark.parametrize("flag", [None, "0", "1"])
async def test_opt_in_and_independent_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str | None
) -> None:
    if flag is None:
        monkeypatch.delenv("TASKMIND_FUSION_MEMORY", raising=False)
    else:
        monkeypatch.setenv("TASKMIND_FUSION_MEMORY", flag)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    registry = Mock(spec=ModelAdapterRegistry)
    main = AsyncMock(spec=ModelAdapter, default_model="main-model", provider="main")
    main.config = ProviderConfig(
        provider="main",
        model="main-model",
        api_key=SecretStr("offline"),
        api_style=ApiStyle.CHAT_COMPLETIONS,
    )
    main.complete_stream.side_effect = lambda request, **kwargs: (
        main.complete.return_value
    )
    main.complete.return_value = ModelResponse(
        id="offline", provider="main", model="main-model", message=_MSG
    )
    other = AsyncMock(default_model="reflect-model", provider="reflect")
    registry.get.side_effect = lambda p: other if p == "reflect" else main
    app = Application(
        provider="main",
        model="main-model",
        registry=registry,
        database=tmp_path / "db.sqlite",
        workspace_root=tmp_path,
        tasks_dir=tmp_path / "tasks",
        mcp_config=tmp_path / "mcp.json",
        memory_dir=tmp_path / "memory",
        skills_user_dir=tmp_path / "skills",
        skills_project_dir=tmp_path / "project-skills",
        memory_reflection_config=MemoryReflectionConfig(
            _env_file=None, enabled=True, provider="reflect", model=None
        ),
        memory_maintenance_config=MemoryMaintenanceConfig(
            _env_file=None, enabled=False
        ),
        skill_learning_settings=SkillLearningSettings(
            _env_file=None,
            skill_learning_enabled=False,
            skill_learning_data_dir=tmp_path / "learning",
        ),
    )
    await app.start()
    try:
        fusion = app.memory_manager.fusion
        if flag != "1":
            assert fusion is None
            assert not (app.memory_manager.memory_dir / "facts").exists()
            return
        assert fusion.registry is registry
        assert (fusion.provider, fusion.model) == ("reflect", "reflect-model")
        fake = AsyncMock(spec=FusionMemory)
        fake.context.return_value = _FACT
        fake.snapshot.return_value = (("项目", "门槛", 7),)
        fake.learn.return_value = (1, ModelUsage(total_tokens=17))
        app.memory_manager.fusion = fake
        result = await app.runtime.run(_TEXT)
        assert result.ok, result.error
        model_call = main.complete.await_args or main.complete_stream.await_args
        assert _FACT in model_call.args[0].messages
        assert _FACT not in result.messages
    finally:
        await app.close()
    fake.snapshot.assert_awaited_once()
    fake.learn.assert_awaited_once_with(
        result.run_id, _TEXT, snapshot=(("项目", "门槛", 7),)
    )
    other.complete.assert_not_awaited()
