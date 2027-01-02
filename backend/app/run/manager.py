"""Run Manager V1：统一创建、查询、取消和恢复 Agent Run 的生命周期。

职责边界（本模块不做的事）：
- 不复制 AgentRuntime 的 agent loop（直接复用现有 ``AgentRuntime.run_stream``）；
- 不复制 Checkpoint / Trace 数据结构；
- 不构建 Context、不执行 Tool、不加载 Skill、不推进 Task。

RunManager 只负责“Run 生命周期对象”：把一次 Agent 执行包装成可持久化、
可查询、可取消、可恢复的 Run，并负责进程重启后的 reconciliation。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from app.agent.events import AgentEventHandler
from app.agent.result import AgentResult
from app.agent.runtime import AgentRuntime
from app.checkpoint import CheckpointStatus, SQLiteCheckpointStore
from app.context import ConversationSummaryState
from app.models.types import AgentMode
from app.run_scope import RunScope, current_run_scope, ensure_active
from app.verification import DeliveryRequirement

if TYPE_CHECKING:  # 仅类型引用，避免运行时耦合
    from app.approval import SQLiteApprovalStore

from . import occurrences
from .models import TERMINAL_STATUSES, Run, RunStatus
from .ownership import DatabaseInUseError, DatabaseOwner, acquire_guard
from .store import SQLiteRunStore

_STALE_RUN_ERROR = "process restarted; run did not reach a terminal state"
_STALE_PENDING_ERROR = "process restarted; run never started"
logger = logging.getLogger("taskmind.run.manager")
RunFinalizer = Callable[[str], Awaitable[object] | object]


@dataclass(slots=True)
class RunResultSlot:
    """Caller-owned result for one attempt. Read after wait(), never reused."""

    value: AgentResult | None = None


class RunManager:
    """Run 生命周期管理入口（V1：start / get / list / cancel / recover）。"""

    def __init__(
        self,
        run_store: SQLiteRunStore,
        checkpoint_store: SQLiteCheckpointStore,
        runtime: AgentRuntime,
        approval_store: SQLiteApprovalStore | None = None,
        run_finalizers: Sequence[RunFinalizer] = (),
        *,
        database_owner: DatabaseOwner | None = None,
    ) -> None:
        self._run_store = run_store
        self._checkpoint_store = checkpoint_store
        self._runtime = runtime
        self._database_owner = database_owner
        self._recovering = False
        self._starting = 0
        self._accepting = True
        self._starts_drained = asyncio.Event()
        self._starts_drained.set()
        # Run 取消时清理其下无人等待的 PENDING approval（可选注入）。
        self._approval_store = approval_store
        self._run_finalizers = tuple(run_finalizers)
        # 进程内正在执行的 Run → asyncio.Task（用于 cancel / wait）。
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._scopes: dict[str, RunScope] = {}
        # Only direct start/recover callers using result(id) need this cache.
        self._last_results: dict[str, AgentResult] = {}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def initialize(self) -> tuple[Run, ...]:
        """建表并执行启动 reconciliation，返回被修正的陈旧 Run。"""

        return await self._recover(initialize=True)

    async def reconcile(self) -> tuple[Run, ...]:
        return await self._recover(initialize=False)

    async def stop_accepting(self) -> None:
        """关闭入口，等待创建请求登记到活动集合，或等恢复写入结束。"""

        self._accepting = False
        await self._starts_drained.wait()

    def _guard(self, *, shared: bool) -> DatabaseOwner | None:
        path = getattr(self._run_store, "database_path", None)
        if path is None:  # 非文件存储
            return None
        return acquire_guard(path, self._database_owner, shared=shared)

    async def _recover(self, *, initialize: bool) -> tuple[Run, ...]:
        if (
            not self._accepting
            or self._recovering
            or self._starting
            or self._active_tasks
        ):
            return ()
        try:
            guard = self._guard(shared=False)
        except DatabaseInUseError:
            # 独立使用管理器时，其他执行者仍活跃，不能推断运行已中断。
            return ()
        self._recovering = True
        self._starts_drained.clear()
        try:
            if initialize:
                await self._run_store.initialize()
            return await self._reconcile_owned()
        finally:
            self._recovering = False
            self._starts_drained.set()
            if guard is not None:
                guard.release()

    async def _reconcile_owned(self) -> tuple[Run, ...]:
        """进程重启后的统一 reconciliation（Run 与 Checkpoint 一起处理）。

        RUNNING 是进程级事实：进程重启后，当前进程内不可能存在这些 Run 的
        Agent execution，不能让它永远留在 RUNNING。所有启动恢复逻辑统一收敛
        到这里（CLI 只展示结果、不再直接改生命周期状态）。

        顺序：
        1. Checkpoint 层：先把所有遗留 RUNNING Checkpoint 转 INTERRUPTED
           （checkpoint.recover_running 不区分会话，处理全部遗留记录）；
        2. Run 层：
           - 遗留 PENDING：已绑定调度认领的交由调度器继续启动原 Run，
             其余没有执行者的归入 FAILED 终态；
           - 遗留 RUNNING：基于 Checkpoint 事实修正 ——
             * 有 Checkpoint（已转 INTERRUPTED）→ Run 转 INTERRUPTED；
             * Checkpoint 已是 COMPLETED / FAILED → Run 同步为对应终态
               （Checkpoint 是“执行边界”的事实源，说明 Run 状态更新滞后）；
             * 不存在 Checkpoint → Run 转 FAILED（没有可恢复状态）。
        """

        if self._checkpoint_store is not None:
            await self._checkpoint_store.recover_running()
        await self._run_store.requeue_unentered()
        reconciled: list[Run] = []
        async for run in self._run_store.iter_for_recovery():
            if run.status is RunStatus.PENDING:
                updated = await self._run_store.mark_failed(
                    run.id,
                    error=_STALE_PENDING_ERROR,
                )
                reconciled.append(updated)
                continue
            checkpoint = await self._checkpoint_store.get(run.id)
            if checkpoint is None:
                updated = await self._run_store.mark_failed(
                    run.id,
                    error=_STALE_RUN_ERROR
                    + " (no recoverable checkpoint)"
                    + (
                        " automation outcome unknown; not replayed"
                        if run.source == "automation"
                        else ""
                    ),
                )
            elif checkpoint.status is CheckpointStatus.INTERRUPTED:
                updated = await self._run_store.mark_interrupted(
                    run.id,
                    error=_STALE_RUN_ERROR + " (recoverable checkpoint preserved)",
                )
            elif checkpoint.status is CheckpointStatus.COMPLETED:
                updated = await self._run_store.mark_completed(
                    run.id,
                    stop_reason=(
                        checkpoint.stop_reason.value
                        if checkpoint.stop_reason is not None
                        else None
                    ),
                )
            else:  # FAILED
                updated = await self._run_store.mark_failed(
                    run.id,
                    error=checkpoint.error,
                )
            reconciled.append(updated)
        return tuple(reconciled)

    # ------------------------------------------------------------------
    # start / get / list
    # ------------------------------------------------------------------

    async def start(
        self,
        user_message: str,
        *,
        conversation_id: str | None = None,
        history: tuple[Any, ...] = (),
        summary_state: ConversationSummaryState | None = None,
        event_handler: AgentEventHandler | None = None,
        result_slot: RunResultSlot | None = None,
        recovery_run_id: str | None = None,
        recovered_from_run_id: str | None = None,
        source: str | None = None,
        source_id: str | None = None,
        scheduled_for: datetime | None = None,
        triggered_at: datetime | None = None,
        mode: AgentMode = AgentMode.NORMAL,
        delivery_requirement: DeliveryRequirement | None = None,
    ) -> tuple[str, asyncio.Task[None]]:
        """创建一个新 Run 并开始异步执行，返回 (run_id, task)。

        Run 生命周期：PENDING → RUNNING →（执行结束后）COMPLETED / FAILED /
        CANCELLED / INTERRUPTED。调用方通过 ``wait()`` 等待完成，或通过
        ``cancel()`` 主动取消。

        传入本次调用专用的 ``result_slot`` 时，完整结果由调用方持有，
        等待完成后读取。省略时保留 ``result(run_id)`` 查询方式。

        ``source / source_id / scheduled_for / triggered_at`` 是触发来源
        provenance（如 automation_id），随 Run 一起持久化；``mode`` 是本次
        执行的模式（NORMAL / PLAN），一并持久化。
        """

        ensure_active()
        if not self._accepting:
            raise RuntimeError("RunManager is shutting down")
        if recovery_run_id is None:
            recovery_run_id = recovered_from_run_id
        if recovery_run_id is not None:
            if recovered_from_run_id not in (None, recovery_run_id):
                raise ValueError("recovery source IDs must match")
            recovered_from_run_id = recovery_run_id
        if self._recovering:
            raise DatabaseInUseError("run recovery in progress")
        guard = self._guard(shared=True)
        self._starting += 1
        self._starts_drained.clear()
        claim_id = occurrences.current_claim.get() if source == "automation" else None
        ready = asyncio.get_running_loop().create_future() if claim_id else None
        try:
            run = await self._run_store.create(
                conversation_id=conversation_id,
                user_message=user_message,
                recovered_from_run_id=recovered_from_run_id,
                source=source,
                source_id=source_id,
                scheduled_for=scheduled_for,
                triggered_at=triggered_at,
                mode=mode,
            )
            await self._run_store.mark_started(run.id)
            self._scopes[run.id] = RunScope(
                parent=current_run_scope.get(), run_id=run.id
            )
            task = asyncio.create_task(
                self._execute(
                    run.id,
                    user_message=user_message,
                    conversation_id=conversation_id,
                    history=history,
                    summary_state=summary_state,
                    event_handler=event_handler,
                    result_slot=result_slot,
                    recovery_run_id=recovery_run_id,
                    mode=mode,
                    delivery_requirement=delivery_requirement,
                    claim_id=claim_id,
                    ready=ready,
                )
            )
            self._active_tasks[run.id] = task
            if guard is not None:
                task.add_done_callback(lambda _: guard.release())
        except BaseException:
            if guard is not None:
                guard.release()
            raise
        finally:
            self._starting -= 1
            if not self._starting:
                self._starts_drained.set()
        if ready is not None and not await asyncio.shield(ready):
            raise occurrences.OccurrenceRevoked("automation did not enter runtime")
        return run.id, task

    async def wait(self, run_id: str) -> Run:
        """等待 Run 执行结束并返回最终 Run 记录（幂等，可多次调用）。"""

        task = self._active_tasks.get(run_id)
        if task is not None:
            scope = self._scopes[run_id]
            parent = current_run_scope.get()
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # A cancelled observer must not kill a shared Run. A cancelled
                # delegator owns its child and must join it before unwinding.
                caller = asyncio.current_task()
                if caller is not None and caller.cancelling():
                    if (
                        parent is not None
                        and scope.parent is parent
                        and not task.done()
                    ):
                        await self.cancel(run_id)
                    raise
                # Only the observed Run stopped. Its terminal state is readable.
        return await self._run_store.require(run_id)

    def result(self, run_id: str) -> AgentResult | None:
        """返回本进程内最近一次执行的 AgentResult（用于 CLI 读取最终消息）。"""

        return self._last_results.get(run_id)

    def forget_results(self, run_ids: tuple[str, ...]) -> None:
        """清理已删除 Run 的进程内结果缓存。"""

        for run_id in run_ids:
            if run_id in self._active_tasks:
                raise RuntimeError(f"cannot forget active run: {run_id}")
            self._last_results.pop(run_id, None)

    async def get_run(self, run_id: str) -> Run | None:
        return await self._run_store.get(run_id)

    async def list_runs(
        self,
        *,
        conversation_id: str | None = None,
        status: RunStatus | str | None = None,
        limit: int = 20,
    ) -> tuple[Run, ...]:
        return await self._run_store.list_runs(
            conversation_id=conversation_id,
            status=status,
            limit=limit,
        )

    @property
    def active_run_ids(self) -> tuple[str, ...]:
        return tuple(
            run_id for run_id, task in self._active_tasks.items() if not task.done()
        )

    # ------------------------------------------------------------------
    # cancel
    # ------------------------------------------------------------------

    async def cancel(self, run_id: str) -> Run:
        """取消正在执行的 Run。

        通过取消底层 asyncio.Task 向 AgentRuntime 发出取消信号：
        - Agent loop 在安全边界（checkpoint 保存点 / 工具执行 await 点）停止；
        - 不会启动新的 Agent Step / Tool（循环被取消）；
        - 已记录的 Trace 事件保留在 TraceStore；
        - AgentRuntime 会把 Checkpoint 转 INTERRUPTED（保留 pending_tool_calls /
          completed_tool_results，未决工具语义为“不确定，禁止直接重试”）；
        - Run 最终状态为 CANCELLED（终态）。

        已经进入终态的 Run 不能被取消（由状态转换校验拒绝）。
        """

        run = await self._run_store.require(run_id)
        if run.status in TERMINAL_STATUSES:
            # 幂等：run 已进入终态，取消是 no-op。前端暂停/停止按钮可能因
            # run.status 广播延迟而仍可点击，此时应无副作用地返回当前状态。
            return run
        guard = None if run_id in self._active_tasks else self._guard(shared=False)
        try:
            return await self._cancel_owned(run)
        finally:
            if guard is not None:
                guard.release()

    async def _cancel_owned(self, run: Run) -> Run:
        run_id = run.id
        if run.status not in {RunStatus.PENDING, RunStatus.RUNNING}:
            raise ValueError(f"cannot cancel run in state {run.status.value}")
        if run.status is RunStatus.PENDING:
            # PENDING 尚未进入执行，沿用既有状态机的 PENDING → FAILED；
            # 会话删除随后会移除该记录，不把“从未启动”伪装成执行中取消。
            updated = await self._run_store.mark_failed(
                run_id,
                error="conversation deleted before execution started",
            )
            await self._cancel_pending_approvals(run_id)
            await self._run_finalizers_for(run_id)
            return updated
        task = self._active_tasks.get(run_id)
        if task is None or task.done():
            # 进程内没有活跃执行（例如记录恢复自持久化的 RUNNING 但 task 已消失），
            # 无法发送取消信号 —— 直接标记 CANCELLED。
            try:
                updated = await self._run_store.mark_cancelled(
                    run_id,
                    error="cancelled without active execution",
                )
            except ValueError:
                latest = await self._run_store.require(run_id)
                if latest.status in TERMINAL_STATUSES:
                    return latest
                raise
            await self._cancel_pending_approvals(run_id)
            await self._run_finalizers_for(run_id)
            return updated
        await self._stop_active(run_id, task)
        updated = await self._run_store.require(run_id)
        await self._cancel_pending_approvals(run_id)
        return updated

    async def _stop_active(
        self, run_id: str, task: asyncio.Task[None], *, pause: bool = False
    ) -> None:
        scope = self._scopes[run_id]
        # The first stop or final commit wins, without yielding between the
        # decision and cancellation. Only _execute writes the active Run.
        if not scope.stopped and not scope.committing:
            scope.pause_requested = pause
            scope.stopped = True
            # A Task cancelled before its first tick never runs its finally
            # block. Let _execute enter once and fail its opening scope check.
            if scope.started:
                task.cancel()
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done():
                raise

    async def cancel_for_conversation(
        self,
        conversation_id: str,
    ) -> tuple[Run, ...]:
        """取消会话下全部 PENDING/RUNNING Run，供会话删除统一收口。"""

        active = await self._run_store.list_for_conversation(
            conversation_id,
            active_only=True,
        )
        cancelled: list[Run] = []
        for run in active:
            current = await self._run_store.get(run.id)
            if current is None or current.status in TERMINAL_STATUSES:
                continue
            cancelled.append(await self.cancel(run.id))
        return tuple(cancelled)

    async def interrupt(self, run_id: str) -> Run:
        """暂停（中断）正在执行的 Run，保留可恢复 Checkpoint。

        执行中先登记暂停请求，由执行者写入中断状态和检查点。
        已开始提交结果时等待提交结束，保留最终结果。
        """

        run = await self._run_store.require(run_id)
        if run.status in TERMINAL_STATUSES:
            return run
        if run.status is not RunStatus.RUNNING:
            raise ValueError(f"cannot interrupt run in state {run.status.value}")
        task = self._active_tasks.get(run_id)
        if task is not None and not task.done():
            await self._stop_active(run_id, task, pause=True)
            # A successor interrupted before its first tick needs its source.
            if (
                run.recovered_from_run_id is not None
                and (await self._run_store.require(run_id)).status
                is RunStatus.INTERRUPTED
            ):
                await self._checkpoint_store.preserve_early_recovery(
                    run_id, source_run_id=run.recovered_from_run_id
                )
        else:
            guard = self._guard(shared=False)
            try:
                await self._run_store.mark_interrupted(
                    run_id, error="interrupted by user",
                )
            except ValueError:
                latest = await self._run_store.require(run_id)
                if latest.status in TERMINAL_STATUSES:
                    return latest
                raise
            finally:
                if guard is not None:
                    guard.release()
        updated = await self._run_store.require(run_id)
        await self._cancel_pending_approvals(run_id)
        return updated

    async def _cancel_pending_approvals(self, run_id: str) -> None:
        """Run 取消后清理该 run 下无人等待的 PENDING approval。"""

        if self._approval_store is not None:
            await self._approval_store.cancel_pending_for_run(run_id)

    async def _run_finalizers_for(self, run_id: str) -> None:
        """运行幂等资源清理；故障只记日志，不改变已确定的 Run 终态。"""

        for finalizer in self._run_finalizers:
            try:
                result = finalizer(run_id)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("run finalizer failed for %s", run_id)

    # ------------------------------------------------------------------
    # recover
    # ------------------------------------------------------------------

    async def recover(
        self,
        run_id: str,
        *,
        history: tuple[Any, ...] = (),
        summary_state: ConversationSummaryState | None = None,
        event_handler: AgentEventHandler | None = None,
        result_slot: RunResultSlot | None = None,
    ) -> tuple[str, asyncio.Task[None]]:
        """恢复一个 INTERRUPTED Run。

        复用现有 Checkpoint 恢复协议（不重造第二套）：
        - 校验目标 Run 是 INTERRUPTED 且存在可恢复（INTERRUPTED 且未 recovered）
          Checkpoint；
        - 以同一个 conversation 启动一个新的 Run，把旧 Run 的 Checkpoint 通过
          ``recovery_run_id`` 交给 AgentRuntime；
        - RunStore 原子检查同一来源的后继并创建新 Run；后继再次中断时，
          从该后继继续恢复。AgentRuntime 注入已完成结果及未决调用核对提示；
        - 新 Run 正常结束后，Checkpoint 层 ``mark_recovered`` 把旧中断标记为已处理；
        - 旧 Run 保持 INTERRUPTED（生命周期事实），新 Run 记录
          recovered_from_run_id 指向旧 Run。
        """

        run = await self._run_store.require(run_id)
        if run.status is not RunStatus.INTERRUPTED:
            raise ValueError(
                f"only interrupted run can be recovered: {run_id} ({run.status.value})"
            )
        checkpoint = await self._checkpoint_store.get_unrecovered(run_id)
        if checkpoint is None:
            raise ValueError(f"no recoverable checkpoint for run {run_id}")
        return await self.start(
            checkpoint.user_message.content or run.user_message,
            conversation_id=run.conversation_id,
            history=history,
            summary_state=summary_state,
            event_handler=event_handler,
            result_slot=result_slot,
            recovery_run_id=run_id,
            recovered_from_run_id=run_id,
            # 恢复后的新 Run 沿用旧 Run 的执行模式。
            mode=run.mode,
        )

    # ------------------------------------------------------------------
    # 内部执行
    # ------------------------------------------------------------------

    async def _execute(
        self,
        run_id: str,
        *,
        user_message: str,
        conversation_id: str | None,
        history: tuple[Any, ...],
        summary_state: ConversationSummaryState | None,
        event_handler: AgentEventHandler | None,
        result_slot: RunResultSlot | None,
        recovery_run_id: str | None,
        mode: AgentMode,
        delivery_requirement: DeliveryRequirement | None,
        claim_id: str | None,
        ready: asyncio.Future[bool] | None,
    ) -> None:
        scope = self._scopes[run_id]
        scope.started = True
        token = current_run_scope.set(scope)
        try:
            result: AgentResult | None = None
            try:
                ensure_active()
                if claim_id is not None and ready is not None:
                    await self._run_store.enter_automation(run_id, claim_id)
                    ready.set_result(True)
                    occurrences.current_claim.set(None)
                async for event in self._runtime.run_stream(
                    user_message,
                    history=history,
                    conversation_id=conversation_id,
                    event_handler=event_handler,
                    summary_state=summary_state,
                    run_id=run_id,
                    recovery_run_id=recovery_run_id,
                    mode=mode,
                    **(
                        {"delivery_requirement": delivery_requirement}
                        if delivery_requirement is not None
                        else {}
                    ),
                ):
                    if event.result is not None:
                        result = event.result
                if not scope.committing:
                    ensure_active()
                scope.stopped = True
            except asyncio.CancelledError:
                scope.stopped = True
                current = await self._run_store.get(run_id)
                if current is None or current.status is RunStatus.RUNNING:
                    if scope.pause_requested:
                        await self._run_store.mark_interrupted(
                            run_id, error="interrupted by user",
                        )
                    else:
                        await self._run_store.mark_cancelled(
                            run_id, error="cancelled by user",
                        )
                raise
            except occurrences.OccurrenceRevoked:
                scope.stopped = True
                if ready is not None and not ready.done():
                    await self._run_store.requeue_unentered(run_id)
                    current = await self._run_store.require(run_id)
                    if current.status is RunStatus.RUNNING:
                        await self._run_store.mark_failed(
                            run_id, error="automation revoked before execution"
                        )
                    return
                raise
            except BaseException as exc:  # noqa: BLE001
                scope.stopped = True
                await self._run_store.mark_failed(
                    run_id,
                    error=f"{type(exc).__name__}: {exc}",
                )
                return

            if result is None:
                await self._run_store.mark_failed(
                    run_id,
                    error="agent produced no result",
                )
                return
            # A conversation consumes its own result, including failed attempts.
            # If the waiter goes away, no process-wide entry outlives the task.
            if result_slot is None:
                self._last_results[run_id] = result
            else:
                result_slot.value = result
            if result.ok:
                await self._run_store.mark_completed(
                    run_id,
                    stop_reason=result.stop_reason.value,
                    verification=result.verification,
                )
            else:
                await self._run_store.mark_failed(
                    run_id,
                    error=(
                        result.error.message
                        if result.error is not None
                        else result.stop_reason.value
                    ),
                    stop_reason=result.stop_reason.value,
                    verification=result.verification,
                )
        finally:
            scope.stopped = True
            scope.sandbox_files.clear()
            current_run_scope.reset(token)
            try:
                await self._run_finalizers_for(run_id)
            finally:
                self._active_tasks.pop(run_id, None)
                self._scopes.pop(run_id, None)
                if ready is not None and not ready.done():
                    ready.set_result(False)


__all__ = ["RunManager", "RunResultSlot"]
