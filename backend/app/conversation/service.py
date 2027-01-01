"""ConversationService：统一的 Conversation 输入执行链。

职责：把“一条输入投递到某个 Conversation”完整执行到底，并统一接入 Trace：

    load 最新持久化 history
      → load Conversation Summary
      → RunManager.start()
      → 等待 Run 完成（含 Trace handler 注入）
      → 获取 AgentResult
      → 把完整 Conversation history 写回 ConversationStore
      → 保存最新 Summary
      → 返回 DispatchResult(run, result, trigger)

CLI、Automation、未来 API / Desktop 都通过它执行，不再各自维护一套
load→start→wait→save 逻辑。本 Service 不包含任何 CLI print/input 逻辑。
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.agent import decision_context
from app.agent.event_stream import EventEmitter
from app.agent.events import (
    AgentEventHandler,
    AgentEventType,
    CompositeEventHandler,
)
from app.agent.profile_context import current_profile
from app.agent.result import AgentResult, AgentStopReason
from app.decision import assess
from app.memory.preferences import mandate
from app.memory.preferences.diagnostics import note
from app.memory.preferences.service import current_turn
from app.models.types import AgentMode, Message, MessageRole
from app.run.manager import RunResultSlot
from app.run.models import RunStatus
from app.trace import SQLiteTraceEventHandler, SQLiteTraceStore
from app.verification import DeliveryRequirement

from .coordinator import ConversationOperationCoordinator
from .inbox import ConversationInboxes, LiveTurn, Send
from .inputs import ConversationSource, TriggerContext
from .store import SQLiteConversationStore, Transcript

if TYPE_CHECKING:  # 避免 app.context ↔ app.conversation 循环导入
    from app.context import SQLiteConversationSummaryStore
    from app.memory.preferences.service import PreferenceTurn
    from app.run import Run, RunManager

logger = logging.getLogger("taskmind.conversation.service")


@dataclass
class DispatchResult:
    """一次 Conversation 输入投递的完整结果。"""

    run: Run
    result: AgentResult
    trigger: TriggerContext
    conversation_id: str | None


class ConversationService:
    """统一执行一次 Conversation 输入（手动 / Automation 同路径）。

    同一 conversation 的 dispatch 按会话串行（per-conversation asyncio.Lock），
    避免两个 Run 同时 load history 后互相 replace_messages 导致消息丢失；
    不同 conversation 仍可并行。
    """

    def __init__(
        self,
        conversation_store: SQLiteConversationStore,
        run_manager: RunManager,
        trace_store: SQLiteTraceStore,
        *,
        summary_store: SQLiteConversationSummaryStore | None = None,
        shared_event_handler: AgentEventHandler | None = None,
        operation_coordinator: ConversationOperationCoordinator | None = None,
        decision_policy: decision_context.Policy = "off",
    ) -> None:
        self._conversation_store = conversation_store
        self.inboxes = ConversationInboxes(conversation_store)
        self._run_manager = run_manager
        self._trace_store = trace_store
        self._summary_store = summary_store
        self.decision_policy = decision_policy
        # 全局共享观察者（如 Desktop WebSocket 广播）：始终与 Trace 一起组合，
        # 手动 / Automation 触发的 Run 最终都进入同一条 broadcast path。
        self._shared_event_handler = shared_event_handler
        self.operation_coordinator = (
            operation_coordinator or ConversationOperationCoordinator()
        )

    async def dispatch(
        self,
        *,
        conversation_id: str | None,
        content: str,
        trigger: TriggerContext | None = None,
        event_handler: AgentEventHandler | None = None,
        on_run_started: Any | None = None,
        mode: AgentMode = AgentMode.NORMAL,
        delivery_requirement: DeliveryRequirement | None = None,
    ) -> DispatchResult:
        """投递一条输入并完整执行（加载最新 → Run → 写回 → Summary）。

        ``event_handler`` 是可选的额外观察者（如 CLI 打印）；Trace 总是由本
        Service 统一注入，Automation 与手动输入走同一条 Trace 路径。

        ``on_run_started`` 可选：Run 创建并拿到 run_id 后、等待完成前被调用
        （``await on_run_started(run_id)``）。Automation 用它立即持久化
        last_run_id —— Run 已启动即记录，崩溃后不会重复补跑。

        ``mode`` 可选：本次执行的模式（NORMAL / PLAN），默认 NORMAL。
        """

        trigger = trigger or TriggerContext(
            source=ConversationSource.MANUAL
        )
        inbox = (
            self.inboxes.get(conversation_id).turn(mode)
            if conversation_id and trigger.source is ConversationSource.MANUAL
            else nullcontext()
        )
        async with (
            self.operation_coordinator.execution(conversation_id),
            inbox as channel,
        ):
            return await self._dispatch_locked(
                channel=channel,
                conversation_id=conversation_id,
                content=content,
                trigger=trigger,
                event_handler=event_handler,
                on_run_started=on_run_started,
                mode=mode,
                delivery_requirement=delivery_requirement,
            )

    async def _dispatch_locked(
        self,
        *,
        channel: LiveTurn | None,
        conversation_id: str | None,
        content: str,
        trigger: TriggerContext,
        event_handler: AgentEventHandler | None,
        on_run_started: Any | None,
        mode: AgentMode,
        delivery_requirement: DeliveryRequirement | None,
    ) -> DispatchResult:
        # 1) 从持久化源加载“触发那一刻最新”的 history / summary。
        base = (
            await self._conversation_store.snapshot(conversation_id)
            if conversation_id is not None else None
        )
        history = base.messages if base else ()
        summary_state = (
            await self._summary_store.load(conversation_id)
            if self._summary_store is not None and conversation_id is not None
            else None
        )

        task = None
        turn = current_turn(conversation_id)
        if (
            self.decision_policy != "off"
            and trigger.source is ConversationSource.MANUAL
            and mode is AgentMode.NORMAL
            and delivery_requirement is None
            and not current_profile(conversation_id)
            # Routing can restrict tools or invoke an extra model request. A
            # missing, skipped or disabled desktop turn must bypass it entirely.
            and (self.decision_policy != "d4" or (turn and await turn.enabled()))
        ):
            assessment = assess(content)
            strict_list = False
            if (
                self.decision_policy == "semantic" and turn is not None
                and not turn.reply_to and turn.connected()
            ):
                from app.agent.neutral_delivery import plan_closed
                from app.memory.preferences import intent

                closed = (
                    plan_closed(content, assessment.mode)
                    if assessment.neutral else None
                )
                if (
                    not (closed and (closed.literal or closed.no_tools))
                    and not assessment.personal
                    and intent.eligible(content, assessment)
                ):
                    extra = await intent.infer(turn.service, content, assessment)
                    assessment, strict_list = extra.decision, extra.strict_list
            if self.decision_policy == "d4":
                from app.agent.choice_route import route

                routing = route(content, assessment)
                if routing.check_required:
                    from app.agent.feasibility import review

                    routing = await review(turn, content, routing)
                assessment = routing.decision
                task = decision_context.routed(conversation_id, content, routing)
                if turn is not None:
                    turn.routing = routing
            else:
                task = decision_context.describe(
                    self.decision_policy, conversation_id, content,
                    assessment=assessment,
                    strict_list=strict_list,
                )
            if turn is not None and self.decision_policy in ("d3", "semantic", "d4"):
                turn.mandate = mandate.bind(assessment, content)
        if turn is not None:
            await turn.prepare(self._conversation_store, history, content)
            # A compound memory control always takes precedence over rendering.
            if task and turn.managed and (
                not turn.routing or turn.event or turn.routing.reason != "delegated"
            ):
                note("neutral", "managed_conflict")
                task = task.guard_only()

        # 2) 统一注入 Trace handler（+ 全局共享观察者 + 本次额外观察者）。
        trace_handler = SQLiteTraceEventHandler(self._trace_store, base=base)
        handlers: list[AgentEventHandler] = [trace_handler]
        if self._shared_event_handler is not None:
            handlers.append(self._shared_event_handler)
        if event_handler is not None:
            handlers.append(event_handler)
        handler: AgentEventHandler = (
            CompositeEventHandler(*handlers)
            if len(handlers) > 1
            else handlers[0]
        )

        # 3) 启动 Run（携带 provenance + mode）并等待完成。
        # The run task inherits this binding. Reset it before other callbacks.
        output = RunResultSlot()
        with decision_context.bind(task):
            run_id, _ = await self._run_manager.start(
                content,
                conversation_id=conversation_id,
                history=history,
                summary_state=summary_state,
                event_handler=handler,
                result_slot=output,
                source=trigger.source.value,
                source_id=trigger.automation_id,
                scheduled_for=trigger.scheduled_for,
                triggered_at=trigger.triggered_at,
                mode=mode,
                **(
                    {"delivery_requirement": delivery_requirement}
                    if delivery_requirement else {}
                ),
            )
        if channel:
            channel.started(run_id)
        if on_run_started is not None:
            await on_run_started(run_id)
        try:
            run = await self._run_manager.wait(run_id)
        except KeyboardInterrupt:
            # 用户 Ctrl+C：取消正在执行的 Run（不残留 task），再向上传播。
            try:
                await self._run_manager.cancel(run_id)
            except (ValueError, KeyError):
                pass
            raise
        result = output.value
        if task and result is not None:
            task.observe(result.content or "", result.ok)
        if result is None:
            result = await self._stopped_result(
                run, conversation_id, handler, history, content, channel,
            )
        await self._commit(conversation_id, result, channel, base, turn)
        return DispatchResult(run, result, trigger, conversation_id)

    async def _stopped_result(
        self, run: Run, cid: str | None, handler: AgentEventHandler,
        history: tuple[Message, ...], content: str, channel: LiveTurn | None,
    ) -> AgentResult:
        # A cancelled runtime has no AgentResult. Preserve inputs already
        # admitted, without reissuing them or recording an incomplete tool pair.
        if run.status is RunStatus.CANCELLED:
            reason = AgentStopReason.CANCELLED
            event = AgentEventType.AGENT_CANCELLED
            text = "Run cancelled：已停止，未生成最终回复。（本轮未完成的内容不会显示）"
        elif run.status is RunStatus.INTERRUPTED:
            reason = AgentStopReason.INTERRUPTED
            event = AgentEventType.AGENT_FAILED
            text = (
                "Run interrupted：已暂停，可从断点继续。"
                "（点击 Recover 从保存的中断点恢复）"
            )
        else:
            raise RuntimeError("RunManager 未返回最终 AgentResult")
        if channel:
            await channel.seal(park=True)
        final = Message(role=MessageRole.ASSISTANT, content=text)
        result = AgentResult(
            run_id=run.id, final_message=final,
            messages=(
                *history,
                *(channel.initial if channel else ()),
                Message(role=MessageRole.USER, content=content),
                *(item.message() for item in (channel.taken if channel else ())),
                final,
            ),
            steered=bool(channel and channel.steered),
            stop_reason=reason,
        )
        emitter = EventEmitter(
            handler=handler, run_id=run.id, conversation_id=cid,
            sequence_offset=await self._trace_store.next_sequence(run.id),
        )
        await emitter.emit(event, message=final, stop_reason=reason, result=result)
        return result

    async def _commit(
        self, cid: str | None, result: AgentResult,
        channel: LiveTurn | None, base: Transcript | None,
        turn: PreferenceTurn | None = None,
    ) -> None:
        if cid is None:
            return
        if channel:
            await channel.seal(park=not result.ok)
        inputs = channel.input_ids if channel else ()
        receipt = turn.receipt(result, result.run_id) if turn else None
        await self._conversation_store.replace_messages(
            cid, result.messages, base=base,
            **({"input_ids": inputs} if inputs else {}),
            **({"preference_turn": receipt} if turn else {}),
        )
        if channel:
            channel.committed = True
        if self._summary_store is not None and result.summary_state is not None:
            await self._summary_store.save(cid, result.summary_state)
        if channel:
            channel.completed = result.ok

    async def recover(
        self,
        run_id: str,
        *,
        resume_inputs: Send | None = None,
        trigger: TriggerContext | None = None,
        event_handler: AgentEventHandler | None = None,
        on_run_started: Any | None = None,
    ) -> DispatchResult:
        """恢复一个 INTERRUPTED Run，并像 dispatch 一样完整收口。

        CLI 与 RPC 的 recover 都收敛到这里，不再各自维护一条
        load→recover→wait→写回 的链路：

            load 最新持久化 history / summary
            → RunManager.recover()（生命周期只归 RunManager）
            → 等待恢复后的 Run 完成（含 Trace handler 注入）
            → 获取 AgentResult
            → 把最终 messages 写回 ConversationStore
            → 保存最新 Summary
            → 返回 DispatchResult

        recover 语义保持：旧 Run 保持 INTERRUPTED；新 Run 的
        recovered_from_run_id 指向旧 Run（由 RunManager 负责）。
        """

        run = await self._run_manager.get_run(run_id)
        if run is None:
            raise KeyError(f"Run 不存在：{run_id}")
        conversation_id = run.conversation_id
        trigger = trigger or TriggerContext(source=ConversationSource.MANUAL)
        inbox = (
            self.inboxes.get(conversation_id).turn(
                getattr(run, "mode", AgentMode.NORMAL), resume=resume_inputs,
            )
            if conversation_id and getattr(run, "source", None) != "automation"
            else nullcontext()
        )
        async with (
            self.operation_coordinator.execution(conversation_id),
            inbox as channel,
        ):
            return await self._recover_locked(
                channel=channel,
                run_id=run_id,
                conversation_id=conversation_id,
                trigger=trigger,
                event_handler=event_handler,
                on_run_started=on_run_started,
            )

    async def _recover_locked(
        self,
        *,
        channel: LiveTurn | None,
        run_id: str,
        conversation_id: str | None,
        trigger: TriggerContext,
        event_handler: AgentEventHandler | None,
        on_run_started: Any | None,
    ) -> DispatchResult:
        # 1) 从持久化源加载最新 history / summary（与 dispatch 一致）。
        base = (
            await self._conversation_store.snapshot(conversation_id)
            if conversation_id is not None else None
        )
        history = base.messages if base else ()
        summary_state = (
            await self._summary_store.load(conversation_id)
            if self._summary_store is not None and conversation_id is not None
            else None
        )

        # 2) 统一注入 Trace handler（+ 全局共享观察者 + 本次额外观察者）。
        trace_handler = SQLiteTraceEventHandler(self._trace_store, base=base)
        handlers: list[AgentEventHandler] = [trace_handler]
        if self._shared_event_handler is not None:
            handlers.append(self._shared_event_handler)
        if event_handler is not None:
            handlers.append(event_handler)
        handler: AgentEventHandler = (
            CompositeEventHandler(*handlers)
            if len(handlers) > 1
            else handlers[0]
        )

        # 3) 由 RunManager 启动恢复后的新 Run 并等待完成。
        output = RunResultSlot()
        new_run_id, _ = await self._run_manager.recover(
            run_id,
            history=history,
            summary_state=summary_state,
            event_handler=handler,
            result_slot=output,
        )
        if channel:
            channel.started(new_run_id)
        if on_run_started is not None:
            await on_run_started(new_run_id)
        try:
            recovered_run = await self._run_manager.wait(new_run_id)
        except KeyboardInterrupt:
            # 用户 Ctrl+C：取消正在执行的恢复 Run（不残留 task），再向上传播。
            try:
                await self._run_manager.cancel(new_run_id)
            except (ValueError, KeyError):
                pass
            raise
        result = output.value
        if result is None:
            result = await self._stopped_result(
                recovered_run, conversation_id, handler, history,
                recovered_run.user_message, channel,
            )
        await self._commit(conversation_id, result, channel, base)
        return DispatchResult(recovered_run, result, trigger, conversation_id)

    async def is_run_running(self, run_id: str) -> bool:
        """供 Scheduler 做 max_instances 检查（只读 Run 生命周期查询）。"""

        run = await self._run_manager.get_run(run_id)
        return run is not None and run.status.value == "running"


__all__ = ["ConversationService", "DispatchResult"]
