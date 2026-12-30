"""Agent 的公开运行生命周期、恢复边界与流式入口。"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import suppress
from uuid import uuid4

from app.checkpoint import (
    RunCheckpoint,
    SQLiteCheckpointStore,
)
from app.context import ContextManager, ConversationSummaryState
from app.context.desktop import pin_budget
from app.harness.policy import Policy, configured_policy
from app.harness.strategies import Strategy, activate, configured
from app.memory import (
    MemoryMaintenanceReflector,
    MemoryManager,
    PostRunMemoryReflector,
)
from app.memory.preferences.service import current_turn
from app.models.registry import ModelAdapterRegistry
from app.models.replay import tool_replays
from app.models.types import (
    AgentMode,
    Message,
    MessageRole,
    ModelProvider,
)
from app.run_scope import begin_terminal_commit
from app.skills import (
    SkillContextProvider,
    SkillStore,
)
from app.task.context import TaskContextProvider
from app.tools.approval import ApprovalGate
from app.tools.executor import ToolExecutor
from app.tools.hooks import ToolHook
from app.tools.observability import ToolExecutionRecord
from app.tools.output import ToolOutputRecorder
from app.tools.permissions.policy import PermissionPolicyEngine
from app.tools.permissions.store import PermissionRuleStore
from app.tools.recovery import reconcile_operations
from app.tools.registry import ToolRegistry
from app.verification import DeliveryRequirement
from app.verification.session import DeliverySession, current_delivery

from .budget import (
    RunBudget,
    RunBudgetConfig,
)
from .budget_scope import BudgetScope
from .decision_context import current as current_neutral
from .delivery import finalize_delivery
from .event_stream import (
    STREAM_FINISHED as _STREAM_FINISHED,
)
from .event_stream import (
    EventEmitter as _EventEmitter,
)
from .event_stream import (
    QueueEventHandler as _QueueEventHandler,
)
from .events import (
    AgentEvent,
    AgentEventHandler,
    AgentEventType,
    CompositeEventHandler,
    NullEventHandler,
)
from .loop import AgentLoop
from .memory_post_run import PostRunMemoryCoordinator
from .post_run_processor import PostRunSubmitResult
from .profile_context import current_profile
from .recovery import finalize_recovery
from .result import (
    AgentResult,
)
from .slash_commands import MANUAL_SELECTION, MCPToolLookup, selections
from .turn_input import current_input


class AgentRuntime:
    """运行模型，直到返回最终消息或循环必须停止。"""

    def __init__(
        self,
        model_registry: ModelAdapterRegistry,
        tool_registry: ToolRegistry,
        *,
        provider: ModelProvider | str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        max_steps: int = 12,
        max_tool_rounds: int | None = None,
        max_output_tokens: int | None = None,
        tool_executor: ToolExecutor | None = None,
        tool_hooks: Sequence[ToolHook] = (),
        approval_gate: ApprovalGate | None = None,
        policy_engine: PermissionPolicyEngine | None = None,
        rule_store: PermissionRuleStore | None = None,
        context_manager: ContextManager | None = None,
        task_context_provider: TaskContextProvider | None = None,
        checkpoint_store: SQLiteCheckpointStore | None = None,
        memory_manager: MemoryManager | None = None,
        memory_reflector: PostRunMemoryReflector | None = None,
        memory_maintenance_reflector: MemoryMaintenanceReflector | None = None,
        skill_store: SkillStore | None = None,
        skill_context_provider: SkillContextProvider | None = None,
        mcp_lookup: MCPToolLookup | None = None,
        tool_output_recorder: ToolOutputRecorder | None = None,
        post_run_submit: Callable[..., PostRunSubmitResult] | None = None,
        run_budget_config: RunBudgetConfig | None = None,
        prefix_reuse_enabled: bool = True,
        verification_mode: str = "enforce",
        task_verification_mode: str | None = None,
        harness_policy: Policy | str | None = None,
        adaptive_strategy: Strategy | str | None = None,
    ) -> None:
        modes = {"observe", "enforce"}
        if (
            verification_mode not in modes
            or task_verification_mode not in modes | {None}
        ):
            raise ValueError("verification mode must be observe or enforce")
        self._verify = verification_mode == "enforce"
        self._strategy = (
            configured() if adaptive_strategy is None else Strategy(adaptive_strategy)
        )
        self._verify_tasks = (task_verification_mode or verification_mode) == "enforce"
        self._tool_registry = tool_registry
        self._task_context_provider = task_context_provider
        if max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        if max_output_tokens is not None and max_output_tokens < 1:
            raise ValueError("max_output_tokens must be at least 1")
        if max_tool_rounds is not None and max_tool_rounds < 1:
            raise ValueError("max_tool_rounds must be at least 1")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None")
        if memory_reflector is not None and memory_manager is None:
            raise ValueError("memory_reflector requires memory_manager")
        if memory_maintenance_reflector is not None and memory_manager is None:
            raise ValueError("memory_maintenance_reflector requires memory_manager")
        if skill_context_provider is not None and skill_store is None:
            raise ValueError("skill_context_provider requires skill_store")

        self._system_prompt = (
            system_prompt
            if system_prompt is not None and system_prompt.strip()
            else None
        )
        self._context_manager = context_manager or ContextManager()
        self._checkpoint_store = checkpoint_store
        self._post_run = PostRunMemoryCoordinator(
            manager=memory_manager,
            reflector=memory_reflector,
            maintenance_reflector=memory_maintenance_reflector,
            task_context_provider=task_context_provider,
            submit=post_run_submit,
        )
        self._run_budget = RunBudget(run_budget_config)
        self._tool_executor = tool_executor or ToolExecutor(
            tool_registry,
            approval_gate=approval_gate,
            policy_engine=policy_engine,
            rule_store=rule_store,
            hooks=tool_hooks,
            output_recorder=tool_output_recorder,
        )
        self._loop = AgentLoop(
            harness_policy=(
                configured_policy()
                if harness_policy is None
                else Policy(harness_policy)
            ),
            model_registry=model_registry,
            tool_registry=tool_registry,
            tool_executor=self._tool_executor,
            provider=provider,
            model=model,
            system_prompt=self._system_prompt,
            max_steps=max_steps,
            max_tool_rounds=max_tool_rounds,
            max_output_tokens=max_output_tokens,
            context_manager=self._context_manager,
            task_context_provider=task_context_provider,
            checkpoint_store=checkpoint_store,
            memory_manager=memory_manager,
            skill_store=skill_store,
            skill_context_provider=skill_context_provider,
            mcp_lookup=mcp_lookup,
            prefix_reuse_enabled=prefix_reuse_enabled,
        )

    @property
    def tool_executor(self) -> ToolExecutor:
        return self._tool_executor

    @property
    def tool_records(self) -> tuple[ToolExecutionRecord, ...]:
        """返回工具执行器当前累计保存的观测记录。"""
        return self._tool_executor.execution_records

    async def run(
        self,
        user_input: str,
        *,
        history: Sequence[Message] = (),
        conversation_id: str | None = None,
        event_handler: AgentEventHandler | None = None,
        summary_state: ConversationSummaryState | None = None,
        run_id: str | None = None,
        recovery_run_id: str | None = None,
        mode: AgentMode = AgentMode.NORMAL,
        delivery_requirement: DeliveryRequirement | None = None,
    ) -> AgentResult:
        """处理一次用户输入并返回完整的运行结果（AgentResult）。

        模型和工具运行时错误不会向外抛出，而是以结构化的
        ``AgentResult.error`` 与停止原因返回。

        ``run_id`` 可选：由调用方指定 Run ID（RunManager 用它把 Run 与
        Checkpoint / Trace 关联），缺省时内部生成。
        ``recovery_run_id`` 可选：显式指定要恢复的旧中断 Checkpoint（对应旧 Run）。
        只有显式传入 ``recovery_run_id`` 时本 Run 才会加载恢复证据；普通调用
        永远不隐式自动恢复 —— 恢复哪个 Run 的决定权属于 RunManager.recover()。
        ``mode`` 可选：一次执行的模式（NORMAL / PLAN），默认 NORMAL。
        """

        run_id = run_id or uuid4().hex
        emitter = _EventEmitter(
            handler=event_handler or NullEventHandler(),
            run_id=run_id,
            conversation_id=conversation_id,
        )
        try:
            # 同一 Runtime 可并发运行多个任务。快照跟随本次调用及其后台闭包。
            channel = current_input(conversation_id, run_id)
            if channel:
                await channel.admit()
            profile = current_profile(conversation_id)
            fusion_snapshot = (
                None if profile else await self._post_run.fusion_snapshot()
            )
            recovery_checkpoint: RunCheckpoint | None = None
            if recovery_run_id is not None:
                if self._checkpoint_store is None:
                    raise ValueError("recovery requires a checkpoint store")
                recovery_checkpoint = await self._checkpoint_store.get_unrecovered(
                    recovery_run_id
                )
                if recovery_checkpoint is None:
                    raise ValueError("recovery checkpoint unavailable")
            continuing = None
            if (
                conversation_id and not recovery_checkpoint and not delivery_requirement
                and isinstance(self._task_context_provider, TaskContextProvider)
                and re.fullmatch(
                    r"(?:请)?(?:继续|执行|开始执行|确认执行)(?:当前|上次的?)?"
                    r"(?:任务|计划|执行)?[。！!]?|continue|execute plan",
                    user_input.strip(), re.I,
                )
            ):
                continuing = await self._task_context_provider.active_delivery(
                    conversation_id
                )
            delivery = await DeliverySession.bind(
                run_id=run_id, conversation_id=conversation_id, user_input=user_input,
                registry=self._tool_registry, checkpoints=self._checkpoint_store,
                recovery=recovery_checkpoint, requirement=delivery_requirement,
                continuing=continuing, mode=mode, enforce=self._verify,
                enforce_tasks=self._verify_tasks,
            )
            if self._checkpoint_store is not None:
                # 恢复通道也能接收插话，不能据此推断原始输入来自手动会话。
                opening = Message(role=MessageRole.USER, content=user_input)
                if recovery_checkpoint:
                    opening.name = recovery_checkpoint.user_message.name
                elif channel and selections((opening,)):
                    opening.name = MANUAL_SELECTION
                await self._checkpoint_store.start(
                    run_id,
                    recovery_run_id=recovery_run_id,
                    delivery=delivery.frozen if delivery else None,
                    conversation_id=conversation_id,
                    user_message=opening,
                )
            token = current_delivery.set(delivery)
            try:
                if recovery_checkpoint and self._checkpoint_store:
                    await reconcile_operations(
                        self._tool_registry, self._checkpoint_store, run_id
                    )
                scope = BudgetScope(
                    run_id, self._run_budget,
                    self._checkpoint_store.model_requests
                    if self._checkpoint_store else None,
                )
                eligible = (
                    mode == AgentMode.NORMAL and self._verify and not delivery
                    and not recovery_checkpoint and scope.parent is None
                )
                strategy = self._strategy if eligible else Strategy.BASELINE
                query = user_input if eligible else ""
                with (
                    pin_budget(self._context_manager),
                    tool_replays(),
                    activate(strategy, query=query) as attempt,
                ):
                    async with scope.activate(
                        recovering=recovery_checkpoint is not None
                    ):
                        if scope.parent is not None:
                            channel = None
                        result = await self._loop.run(
                            run_id,
                            user_input,
                            history=history,
                            conversation_id=conversation_id,
                            emitter=emitter,
                            summary_state=summary_state,
                            recovery_checkpoint=recovery_checkpoint,
                            mode=mode,
                            budget_scope=scope,
                            channel=channel,
                        )
                        if channel and channel.steered:
                            result = result.model_copy(update={"steered": True})
                if delivery:
                    result = await finalize_delivery(delivery, result, len(history))
                elif recovery_checkpoint and self._checkpoint_store:
                    result = await finalize_recovery(self._checkpoint_store, result)
                begin_terminal_commit(run_id)
            except BaseException as exc:
                if self._checkpoint_store is not None:
                    with suppress(Exception):
                        await self._checkpoint_store.interrupt(
                            run_id,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                raise
            finally:
                current_delivery.reset(token)

            if self._checkpoint_store is not None:
                if result.ok:
                    await self._checkpoint_store.complete(
                        run_id,
                        stop_reason=result.stop_reason,
                    )
                    if recovery_checkpoint is not None:
                        with suppress(Exception):
                            await self._checkpoint_store.mark_recovered(
                                recovery_checkpoint.run_id,
                                recovered_by_run_id=run_id,
                            )
                else:
                    await self._checkpoint_store.fail(
                        run_id,
                        stop_reason=result.stop_reason,
                        error=(
                            result.error.message
                            if result.error is not None
                            else None
                        ),
                    )
            # Critical path 在 checkpoint + AGENT_COMPLETED/FAILED 处结束；
            # Memory Reflection 属于 post-run housekeeping，交给独立协调器，
            # 不再阻塞 Run completed / conversation.send。
            await emitter.emit(
                (
                    AgentEventType.AGENT_COMPLETED
                    if result.ok
                    else AgentEventType.AGENT_FAILED
                ),
                step=result.steps or None,
                message=result.final_message,
                usage=result.usage,
                run_budget_unknown_requests=scope.unknown,
                adaptive_hits=attempt.hits,
                adaptive_eligible=eligible,
                adaptive_signals=(
                    tuple(sorted(attempt.observations)) if eligible else ()
                ),
                stop_reason=result.stop_reason,
                error=result.error,
                result=result,
                verification=result.verification,
            )
            preference = current_turn(conversation_id)
            task = current_neutral(conversation_id, user_input)
            if task and task.isolated and (task.restrict or task.guard_memory):
                # A transcription contains alternatives, not a personal choice.
                return result
            if (
                result.steered or profile
                or (preference and preference.protects_feedback)
            ):
                # Reflection pairs the opening input with the answer. After
                # steering that pair omits the user's intervening instructions.
                return result
            await self._post_run.schedule(
                result,
                user_input=user_input,
                conversation_id=conversation_id,
                emitter=emitter,
                fusion_snapshot=fusion_snapshot,
                recheck=delivery.verify if delivery else None,
            )
            return result
        finally:
            with suppress(Exception):
                await self._tool_executor.clear_run_rules(run_id)

    async def run_stream(
        self,
        user_input: str,
        *,
        history: Sequence[Message] = (),
        conversation_id: str | None = None,
        event_handler: AgentEventHandler | None = None,
        summary_state: ConversationSummaryState | None = None,
        run_id: str | None = None,
        recovery_run_id: str | None = None,
        mode: AgentMode = AgentMode.NORMAL,
        delivery_requirement: DeliveryRequirement | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """以事件流方式执行任务，内部复用同一个 ``run()`` 循环。"""

        queue_handler = _QueueEventHandler()
        consumer_closed = False
        handler: AgentEventHandler = queue_handler
        if event_handler is not None:
            handler = CompositeEventHandler(queue_handler, event_handler)

        async def execute() -> None:
            try:
                await self.run(
                    user_input,
                    history=history,
                    conversation_id=conversation_id,
                    event_handler=handler,
                    summary_state=summary_state,
                    run_id=run_id,
                    recovery_run_id=recovery_run_id,
                    mode=mode,
                    delivery_requirement=delivery_requirement,
                )
            finally:
                # A full bounded queue cannot accept a sentinel after aclose().
                if not consumer_closed:
                    await queue_handler.finish()

        task = asyncio.create_task(execute())
        try:
            while True:
                item = await queue_handler.next()
                if item is _STREAM_FINISHED:
                    break
                if isinstance(item, AgentEvent):
                    yield item
            await task
        finally:
            consumer_closed = True
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
