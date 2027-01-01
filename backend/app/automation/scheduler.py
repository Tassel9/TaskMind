"""AutomationScheduler：到时间向 Conversation 投递一条新的输入。

关键链路：

    Automation
        ↓ 到时间（APScheduler DateTrigger）
    AutomationScheduler
        ↓
    ConversationService.dispatch(conversation_id, content, trigger)
        ↓
    RunManager
        ↓
    AgentRuntime

Scheduler 不负责执行 Agent，也不负责 load history / load summary / 写回
Conversation / 处理 Trace —— 这些统一由 ConversationService 完成。
Scheduler 只关心：到时间 → 投递一条 Conversation Input → 拿到 run_id →
更新 Automation 生命周期。

V1 调度模型：每个 ACTIVE Automation 注册一个"下次触发"的一次性
``DateTrigger`` job；每次触发后计算下一次触发时间并注册下一个一次性 job。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.conversation import ConversationSource, TriggerContext
from app.conversation.service import ConversationService
from app.run import occurrences
from app.run.ownership import DatabaseInUseError, DatabaseOwner, acquire_guard

from .models import Automation, AutomationStatus, Schedule, ScheduleKind
from .store import SQLiteAutomationStore

logger = logging.getLogger("taskmind.automation.scheduler")

_JOB_PREFIX = "automation-"


class AutomationScheduler:
    """Automation 生命周期与到点投递（同时充当 Agent 工具的领域门面）。"""

    def __init__(
        self,
        store: SQLiteAutomationStore,
        conversation_service: ConversationService,
        *,
        timezone: str = "UTC",
        database_owner: DatabaseOwner | None = None,
    ) -> None:
        self._store = store
        self._database_owner = database_owner
        self._conversation_service = conversation_service
        self._timezone = ZoneInfo(timezone)
        self._scheduler = AsyncIOScheduler(timezone=self._timezone)
        self._job_ids: dict[str, str] = {}
        self._running: set[str] = set()
        self._inflight: set[asyncio.Task[Any]] = set()
        self._stopping = False
        # 独立调度器可并发投递。只有没有在途投递时才能接管遗留认领。
        path = self._store.database_path
        self._dispatch_lock = path.with_name(path.name + ".dispatch")

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def start(self, *, paused: bool = False) -> None:
        """建表并恢复所有 ACTIVE Automation（应用 misfire 规则）后启动调度器。"""

        access = acquire_guard(
            self._store.database_path, self._database_owner, shared=True
        )
        try:
            await self._start(paused=paused)
        finally:
            if access is not None:
                access.release()

    async def _start(self, *, paused: bool) -> None:
        self._stopping = False
        await self._store.initialize()
        guard = DatabaseOwner(self._dispatch_lock)
        try:
            guard.acquire()
        except DatabaseInUseError:
            # 另一个调度器正在恢复或执行，不能重置其认领和过期时点。
            for automation in await self._store.list_active():
                if automation.next_run_at is not None:
                    self._schedule(automation, automation.next_run_at)
        else:
            try:
                retry = await self._store.reopen_claims()
                for automation in await self._store.list_active():
                    if (automation.id, automation.next_run_at) in retry:
                        self._schedule(automation, datetime.now(UTC))
                    else:
                        await self._restore(automation)
            finally:
                guard.release()
        self._scheduler.start(paused=paused)

    @property
    def busy(self) -> bool:
        return bool(self._running or self._inflight)

    def pause_dispatch(self) -> None:
        """Seal delivery until Host shutdown after an idle workspace switch."""
        self._stopping = True
        self._scheduler.pause()

    def set_foreground(self, active: bool) -> None:
        """Pause new triggers without cancelling active deliveries or rescheduling."""
        if not self._stopping:
            if active:
                self._scheduler.resume()
            else:
                self._scheduler.pause()

    async def shutdown(self) -> None:
        """停掉入口，等待在途回调退出后再让宿主释放执行权。"""

        self._stopping = True
        try:
            self._scheduler.shutdown(wait=False)
        except Exception:  # noqa: BLE001
            logger.debug("automation scheduler already shut down", exc_info=True)
        self._running.clear()
        self._job_ids.clear()
        callbacks = self._inflight.difference({asyncio.current_task()})
        if callbacks:
            for callback in callbacks:
                callback.cancel()
            await asyncio.gather(*callbacks, return_exceptions=True)

    # ------------------------------------------------------------------
    # 领域操作（供 Agent 工具 / CLI 使用）
    # ------------------------------------------------------------------

    async def create_automation(
        self,
        *,
        title: str,
        prompt: str,
        conversation_id: str | None,
        schedule: Schedule,
        next_run_at: datetime,
    ) -> Automation:
        automation = await self._store.create(
            title=title,
            prompt=prompt,
            conversation_id=conversation_id,
            schedule=schedule,
            next_run_at=next_run_at,
        )
        self._schedule(automation, automation.next_run_at)
        return automation

    async def get(self, automation_id: str) -> Automation | None:
        return await self._store.get(automation_id)

    async def resolve(self, identifier: str) -> Automation | None:
        """按完整 ID 或唯一前缀查找。"""

        return await self._store.resolve(identifier)

    async def list(
        self,
        *,
        status: AutomationStatus | str | None = None,
        conversation_id: str | None = None,
        limit: int = 50,
    ) -> tuple[Automation, ...]:
        return await self._store.list(
            status=status,
            conversation_id=conversation_id,
            limit=limit,
        )

    async def cancel(self, automation_id: str) -> Automation:
        automation = await self._store.require(automation_id)
        if automation.status is AutomationStatus.CANCELLED:
            return automation
        updated = await self._store.update_status(
            automation_id,
            AutomationStatus.CANCELLED,
        )
        self._remove_job(automation_id)
        return updated

    async def delete_for_conversation(self, conversation_id: str) -> int:
        """撤销调度并删除会话关联的自动化，防止删除后再次触发。"""

        automations = await self._store.list_for_conversation(conversation_id)
        for automation in automations:
            self._remove_job(automation.id)
        return await self._store.delete_for_conversation(conversation_id)

    async def pause(self, automation_id: str) -> Automation:
        automation = await self._store.require(automation_id)
        if automation.status is not AutomationStatus.ACTIVE:
            raise ValueError(
                f"only active automation can be paused: {automation_id} "
                f"({automation.status.value})"
            )
        updated = await self._store.update_status(
            automation_id,
            AutomationStatus.PAUSED,
        )
        self._remove_job(automation_id)
        return updated

    async def resume(self, automation_id: str) -> Automation:
        automation = await self._store.require(automation_id)
        if automation.status is not AutomationStatus.PAUSED:
            raise ValueError(
                f"only paused automation can be resumed: {automation_id} "
                f"({automation.status.value})"
            )
        now = datetime.now(UTC)
        if automation.schedule.kind is ScheduleKind.ONCE:
            next_run = automation.next_run_at or automation.schedule.run_at or now
        else:
            next_run = self._next_future(automation, now)
        updated = await self._store.update_status(
            automation_id,
            AutomationStatus.ACTIVE,
            next_run_at=next_run,
        )
        await self._restore(updated)
        return await self._store.require(automation_id)

    # ------------------------------------------------------------------
    # 内部：恢复 / 调度
    # ------------------------------------------------------------------

    async def _restore(self, automation: Automation) -> None:
        """启动恢复：应用 misfire 规则后把 Automation 重新接入调度。"""

        now = datetime.now(UTC)
        if automation.schedule.kind is ScheduleKind.ONCE:
            if automation.last_run_id is not None:
                # 已执行过 → 直接完成，不重复触发。
                await self._store.complete_once(automation.id)
                return
            # 唤醒时间可以改变，认领键必须保留原约定时点。
            if automation.next_run_at is None:
                automation = await self._store.set_next_run_at(
                    automation.id, automation.schedule.run_at or now
                )
            self._schedule(automation, max(automation.next_run_at, now))
            return

        # IntervalTrigger 默认从构造时刻重新计时。未到期时沿用持久化的时间。
        if (
            automation.schedule.kind is ScheduleKind.INTERVAL
            and automation.next_run_at is not None
            and automation.next_run_at > now
        ):
            self._schedule(automation, automation.next_run_at)
            return

        # 重复任务：misfire 恢复 —— 不补跑所有错过次数，从未来最近触发点继续。
        next_run = self._next_future(automation, now)
        if automation.next_run_at is None or next_run != automation.next_run_at:
            refreshed = await self._store.set_next_run_at(automation.id, next_run)
            automation = refreshed
        self._schedule(automation, next_run)

    def _schedule(self, automation: Automation, run_at: datetime) -> None:
        """注册（或重排）下一个一次性触发 job。"""

        if self._stopping or automation.status is not AutomationStatus.ACTIVE:
            return
        job = self._scheduler.add_job(
            self._job_func(automation.id, automation.next_run_at),
            trigger=DateTrigger(run_at),
            id=_JOB_PREFIX + automation.id,
            replace_existing=True,
            misfire_grace_time=None,
            # 暂停后立即恢复时，旧回调可能正在退出。真正投递仍由认领串行化。
            max_instances=2,
        )
        self._job_ids[automation.id] = job.id

    def _remove_job(self, automation_id: str) -> None:
        job_id = self._job_ids.pop(automation_id, None)
        if job_id is None:
            return
        try:
            self._scheduler.remove_job(job_id)
        except Exception:  # noqa: BLE001
            pass

    def _job_func(
        self, automation_id: str, scheduled_for: datetime | None = None
    ) -> Any:
        async def _run() -> None:
            try:
                await self._trigger(automation_id, scheduled_for)
            except Exception:  # noqa: BLE001
                # 单个 Automation 失败不能让整个 Scheduler 崩溃。
                logger.exception(
                    "automation trigger failed: %s",
                    automation_id,
                )

        return _run

    # ------------------------------------------------------------------
    # 触发
    # ------------------------------------------------------------------

    async def _trigger(
        self, automation_id: str, scheduled_for: datetime | None = None
    ) -> None:
        """到点触发：向 Conversation 投递一条输入并更新 Automation 生命周期。

        max_instances = 1：若该 Automation 上一次 Run 仍在执行，跳过本次触发
        （coalesce —— 直接把 next_run_at 推进到下一个未来触发点，不新建 Run）。
        """

        if self._stopping or automation_id in self._running:
            return
        access = acquire_guard(
            self._store.database_path, self._database_owner, shared=True
        )
        self._running.add(automation_id)
        callback = asyncio.current_task()
        if callback is not None:
            self._inflight.add(callback)
        guard = DatabaseOwner(self._dispatch_lock)
        try:
            while True:
                try:
                    guard.acquire(shared=True)
                    break
                except DatabaseInUseError:
                    await asyncio.sleep(0.01)
            automation = await self._store.get(automation_id)
            if (
                automation is None
                or automation.status is not AutomationStatus.ACTIVE
                or automation.next_run_at is None
                or (
                    scheduled_for is not None
                    and scheduled_for != automation.next_run_at
                )
            ):
                return
            claim_id = await self._store.claim(automation_id, automation.next_run_at)
            if not claim_id:
                return
            token = occurrences.current_claim.set(claim_id)
            try:
                await self._dispatch(automation)
            except occurrences.OccurrenceRevoked:
                # 若同一计划已恢复，旧任务正在退出时新 job 可能已被消费。
                latest = await self._store.get(automation_id)
                if latest is not None and latest.next_run_at is not None:
                    self._schedule(latest, max(latest.next_run_at, datetime.now(UTC)))
            finally:
                occurrences.current_claim.reset(token)
        finally:
            guard.release()
            if access is not None:
                access.release()
            self._running.discard(automation_id)
            if callback is not None:
                self._inflight.discard(callback)

    async def _dispatch(self, automation: Automation) -> None:
        automation_id = automation.id
        job_id = self._job_ids.get(automation_id)
        now = datetime.now(UTC)
        once = automation.schedule.kind is ScheduleKind.ONCE
        revoked = False
        try:
            if automation.last_run_id is not None and (
                await self._conversation_service.is_run_running(automation.last_run_id)
            ):
                return

            await self._conversation_service.dispatch(
                conversation_id=automation.conversation_id,
                content=automation.prompt,
                trigger=TriggerContext(
                    source=ConversationSource.AUTOMATION,
                    automation_id=automation.id,
                    scheduled_for=automation.next_run_at,
                    triggered_at=now,
                ),
                on_run_started=self._record_run_started(
                    automation_id,
                    triggered_at=now,
                ),
            )
            if once:
                # 一次性任务：Run 已创建并记录 last_run_id，本次触发即进入
                # COMPLETED（保留 last_run_id 供查看 Run 结果；崩溃后也不会
                # 再被当作"从未执行"补跑）。
                await self._store.complete_once(automation_id)
                self._remove_job(automation_id)
        except occurrences.OccurrenceRevoked:
            revoked = True
            raise
        finally:
            # DateTrigger 在回调前已被消费。成功、跳过和投递异常都要续排；
            # Run 信息由 on_run_started 写入，失败时保留此前的记录。
            if not once and not revoked and automation_id in self._running:
                next_run = self._next_future(automation, datetime.now(UTC))
                updated = await self._store.set_next_run_at(automation_id, next_run)
                # 等待 SQLite 时，暂停、取消或关闭可能已经移除了本次注册。
                if (
                    self._job_ids.get(automation_id) == job_id
                    and updated.next_run_at == next_run
                ):
                    self._schedule(updated, next_run)

    def _record_run_started(
        self,
        automation_id: str,
        *,
        triggered_at: datetime,
    ) -> Any:
        """返回 on_run_started 回调：Run 创建后立刻持久化 last_run_id / last_run_at。

        关键：Run 一旦启动（即使未完成、进程随后崩溃），Automation 就已记录
        该 run —— 重启后不会把已启动的一次性 Automation 再当作"从未执行"补跑。
        """

        async def _record(run_id: str) -> None:
            await self._store.mark_triggered(
                automation_id,
                last_run_id=run_id,
                last_run_at=triggered_at,
                next_run_at=None,
            )

        return _record

    # ------------------------------------------------------------------
    # 时间计算
    # ------------------------------------------------------------------

    def _build_trigger(self, schedule: Schedule):
        tz = ZoneInfo(schedule.timezone)
        if schedule.kind is ScheduleKind.INTERVAL:
            return IntervalTrigger(
                seconds=schedule.interval_seconds,
                timezone=tz,
            )
        if schedule.kind is ScheduleKind.CRON:
            return CronTrigger.from_crontab(schedule.cron_expr, timezone=tz)
        return DateTrigger(schedule.run_at)

    def _next_future(self, automation: Automation, now: datetime) -> datetime:
        """计算下一次（未来）触发时间；错过点不会被批量补跑。

        用 APScheduler trigger 的 ``get_next_fire_time`` 计算，从 now 之后取
        第一个未来触发点 —— 天然满足"重复任务不补跑所有错过次数"。
        """

        trigger = self._build_trigger(automation.schedule)
        # CronTrigger 的下界包含当前时刻，跳过恰好命中的本次触发点。
        local_now = (now + timedelta.resolution).astimezone(
            ZoneInfo(automation.schedule.timezone)
        )
        next_local = trigger.get_next_fire_time(None, local_now)
        if next_local is None:
            raise ValueError(f"automation {automation.id} has no future trigger time")
        return next_local.astimezone(UTC)


__all__ = ["AutomationScheduler"]
