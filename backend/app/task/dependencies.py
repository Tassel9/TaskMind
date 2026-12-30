"""宿主授权的结果引用。任务文件保留验收版，反向关系可在启动时重建。"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.artifact.service import ArtifactDigestMismatch, snapshot_file
from app.connectors.workspace import workspace_identity
from app.sandbox.windows import checked_file
from app.tools.base import ToolNotApplied
from app.verification import DeliveryRequirement, FrozenDelivery, workspace_id
from app.verification.csv_sum import MAX_REPORT, read_source
from app.verification.session import DeliverySession, _inspect, current_delivery

from . import review as checks
from .models import ResultGrant, Task, TaskStatus
from .review import matches_result as _matches

if TYPE_CHECKING:
    from app.artifact import ArtifactService, FileSnapshot

    from .store import FileTaskStore


class TaskRef(BaseModel):
    """桌面确认时看到的精确任务和修订号。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    conversation_id: str = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)


Guard = Callable[[], Awaitable[None]]


class _StaleReview(Exception):
    """用户修改了任务或授权，禁止根据观察结果发起下一次读取。"""


class _WorkspaceUnavailable(Exception):
    """工作区暂时不可达。不得把这一事实推断为已撤权或交付版本有变。"""


async def _local_read() -> None:
    """由当前会话的交付授权发起，调用者已持有任务锁。"""


def _output_version(root: Path, path: str) -> str | None:
    """同一读取内核对授权路径及文件身份，避免两次检查间等待其他操作。"""
    try:
        source = checked_file(root, path)
        if source.resolve(strict=True) != source:
            return None
        snapshot = snapshot_file(root, path, max_content_bytes=0)
    except (OSError, ValueError, RuntimeError):
        return None
    return snapshot.version if Path(snapshot.path) == Path(path) else None


def _reopen(task: Task, *, ticket: str | None = None, **updates: object) -> Task:
    """只撤销交付验收，保留步骤、历史运行与已发布副本。"""

    data = task.model_dump()
    data.update(
        revision=task.revision + 1,
        updated_at=datetime.now(UTC),
        verified_run_id=None,
        verified_version=None,
        verified_artifact_id=None,
        review_required=True,
    )
    if task.status is TaskStatus.COMPLETED:
        data.update(status=TaskStatus.ACTIVE, completed_at=None)
    if task.delivery:
        key = checks.binding(ticket, task.id) if ticket else uuid4().hex
        data["delivery"] = task.delivery.model_copy(update={"binding": key})
    data.update(updates)
    return Task.model_validate(data)


class TaskDependencies:
    """只有宿主可修改授权，模型只能继续执行当前有效的交付要求。"""

    def __init__(self, store: FileTaskStore, artifacts: ArtifactService | None) -> None:
        self.store = store
        self.artifacts = artifacts
        self._protected: set[Path] = set()
        if artifacts:
            artifacts.dependencies = self

    @property
    def root(self) -> Path:
        if not self.artifacts:
            raise ValueError("任务依赖需要配置交付工作区")
        return self.artifacts.workspace_root

    async def _graph(self) -> dict[str, Task]:
        return {t.id: t for t in await self.store._all_tasks()}

    async def initialize(self) -> None:
        """恢复路径保护，补齐中断时未写完的失效传播。启动时不打开业务文件。"""
        async with self.store._write_lock:
            graph = await self._graph()
            for task in graph.values():
                self._protect(task)
            for task in graph.values():
                if any(
                    not _matches(ref, graph.get(ref.producer_id))
                    for ref in task.dependencies
                ):
                    await self._invalidate(task.id, graph)

    def _protect(self, task: Task) -> None:
        if task.delivery and task.delivery.binding:
            self._protected.add(Path(task.delivery.requirement.path))

    def preview_size(self, path: str) -> int:
        """给需要核对合计的托管副本保留有界内容。"""
        return MAX_REPORT if Path(path) in self._protected else 0

    @staticmethod
    def _check_output(task: Task, path: str, graph: dict[str, Task]) -> None:
        if any(
            other.id != task.id
            and other.delivery
            and other.delivery.binding
            and Path(other.delivery.requirement.path) == Path(path)
            for other in graph.values()
        ):
            raise ValueError("请为不同的交付任务使用独立路径")

    async def _save(self, task: Task, graph: dict[str, Task]) -> None:
        self._protect(task)
        await self.store._write(task)
        graph[task.id] = task

    @staticmethod
    def _owned(ref: TaskRef, graph: dict[str, Task]) -> Task:
        task = graph.get(ref.task_id)
        if not task or task.owner_conversation_id != ref.conversation_id:
            raise KeyError("任务不存在")
        if task.revision != ref.expected_revision:
            raise ValueError("任务版本已改变，请刷新后重新确认")
        if task.status in (TaskStatus.CANCELLED, TaskStatus.FAILED):
            raise ValueError("已停止的任务无法继续交付")
        return task

    async def _invalidate(
        self,
        task_id: str,
        graph: dict[str, Task],
        *,
        descendants_only: bool = False,
        ticket: str | None = None,
        guard: Guard = _local_read,
    ) -> None:
        """从一条已变化的记录向下游走，只处理引用不再相符的分支。"""
        reverse: dict[str, list[tuple[str, ResultGrant]]] = {}
        for task in graph.values():
            if ticket and task.status in (TaskStatus.CANCELLED, TaskStatus.FAILED):
                continue
            for ref in task.dependencies:
                if not ref.revoked:
                    reverse.setdefault(ref.producer_id, []).append((task.id, ref))
        work = deque([task_id])
        visited = set()
        while work:
            key = work.popleft()
            if key in visited:
                continue
            visited.add(key)
            task = graph.get(key)
            if (
                task
                and not task.review_required
                and task.status not in (TaskStatus.CANCELLED, TaskStatus.FAILED)
                and not (key == task_id and descendants_only)
            ):
                await guard()
                await self._save(_reopen(task, ticket=ticket), graph)
            for target, edge in reverse.get(key, ()):
                if not _matches(edge, graph.get(key)):
                    work.append(target)

    async def removed(self, task_id: str) -> None:
        if self._protected:
            graph = await self._graph()
            await self._invalidate(task_id, graph, descendants_only=True)
            self._protected = {
                Path(t.delivery.requirement.path)
                for t in graph.values()
                if t.delivery and t.delivery.binding
            }

    async def changed(self, before: Task, after: Task) -> None:
        if (
            before.verified_version
            and (
                before.verified_run_id != after.verified_run_id
                or before.verified_version != after.verified_version
                or before.verified_artifact_id != after.verified_artifact_id
                or before.status != after.status
            )
            and self._protected
        ):
            await self._invalidate(after.id, await self._graph(), descendants_only=True)

    async def _input(self, delivery: FrozenDelivery) -> str | None:
        rule = delivery.requirement.csv_sum
        if not rule or workspace_id(self.root) != delivery.workspace_id:
            return None
        source = await asyncio.to_thread(read_source, self.root, rule)
        return source.version if source else None

    async def _intact(self, task: Task, guard: Guard = _local_read) -> bool | None:
        """True 为原版本，False 为确定失效，None 为暂时无法验证。"""
        frozen = task.delivery
        if not frozen or frozen.workspace_id != workspace_id(self.root):
            return None
        req = frozen.requirement
        if req.csv_sum:
            await guard()
            current_input = await self._input(frozen)
            if not current_input or not frozen.input_version:
                return None
            if current_input != frozen.input_version:
                return False
        if not task.verified_version:
            return task.status is not TaskStatus.COMPLETED
        if task.verified_artifact_id:
            assert self.artifacts
            await guard()
            try:
                record = await self.artifacts.store.get(task.verified_artifact_id)
            except (ValueError, OSError, RuntimeError, sqlite3.Error):
                return None
            if (
                not record
                or record.conversation_id != task.owner_conversation_id
                or record.source_path != req.path
                or record.source_version != task.verified_version
            ):
                return False
            await guard()
            try:
                await self.artifacts.readback(record, max_content_bytes=0)
            except ArtifactDigestMismatch:
                return False
            except (ValueError, OSError, RuntimeError):
                return None
        elif req.publish:
            return False
        if req.publish and not req.match_final:
            return True
        await guard()
        current = await asyncio.to_thread(_output_version, self.root, req.path)
        return current == task.verified_version if current else None

    async def _review(
        self,
        task: Task,
        graph: dict[str, Task],
        *,
        skip_self: bool = False,
        interactive: bool = False,
    ) -> bool:
        pending = [task]
        visited = set()
        while pending:
            node = pending.pop()
            if node.id in visited:
                continue
            visited.add(node.id)
            for ref in node.dependencies:
                producer = graph.get(ref.producer_id)
                if not _matches(ref, producer):
                    await self._invalidate(node.id, graph)
                    return False
                assert producer
                pending.append(producer)
            if not (skip_self and node.id == task.id):
                intact = False if node.review_required else await self._intact(node)
                if intact is None:
                    if interactive:
                        raise ValueError("暂时无法核实交付版本，请稍后重试。")
                    return False
                if not intact:
                    await self._invalidate(node.id, graph)
                    return False
        return True

    async def review(self, target: TaskRef) -> tuple[Task, str | None]:
        async with self.store._write_lock:
            graph = await self._graph()
            task = self._owned(target, graph)
            if not task.delivery:
                raise ValueError("请先为任务指定交付文件")
            await self._review(task, graph, interactive=True)
            return graph[task.id], await self._input(task.delivery)

    async def preview_review(self, target: TaskRef) -> dict:
        """桌面先展示确切授权范围。此时不打开业务文件，也不修改任务。"""
        async with self.store._write_lock:
            graph = await self._graph()
            self._owned(target, graph)
            identity = await asyncio.to_thread(workspace_identity, self.root)
            return checks.preview(
                target.model_dump(), graph, identity, workspace_id(self.root)
            )

    async def _authorized_review(
        self, scope: dict, graph: dict[str, Task], observation: dict | None = None
    ) -> bool | None:
        """先验授权版本。身份不符为 False，无法读取目录身份为 None。"""
        try:
            if observation and observation.get("status") == "unsatisfied":
                if not checks.authorized(scope, graph, observation):
                    return False
            else:
                if observation and observation.get("status") == "revoked":
                    return False
                target = TaskRef.model_validate(scope["target"])
                self._owned(target, graph)
                if scope != checks.preview(
                    target.model_dump(),
                    graph,
                    scope["workspace_id"],
                    workspace_id(self.root),
                ):
                    return False
        except (KeyError, ValueError, OSError, TypeError, IndexError):
            return False
        try:
            identity = await asyncio.to_thread(workspace_identity, self.root)
        except (ValueError, OSError):
            return None
        return identity == scope["workspace_id"]

    @asynccontextmanager
    async def review_fence(
        self, scope: dict, observation: dict | None = None
    ) -> AsyncIterator[bool]:
        """在任务锁内复核版本，再允许宿主短事务提交。不得反向取得任务锁。"""
        async with self.store._write_lock:
            valid = await self._authorized_review(
                scope, await self._graph(), observation
            )
            # 工作区离线时，只允许登记或提示「未知」，不开放读取和修改。
            yield valid is True or (
                valid is None
                and observation is not None
                and observation.get("status") == "unknown"
            )

    async def validate_review(
        self, scope: dict, observation: dict | None = None
    ) -> bool:
        async with self.review_fence(scope, observation) as valid:
            return valid

    async def current_review_target(
        self, scope: dict, observation: dict | None = None
    ) -> TaskRef | None:
        async with self.store._write_lock:
            graph = await self._graph()
            if not await self._authorized_review(scope, graph, observation):
                return None
            target = TaskRef.model_validate(scope["target"])
            return target.model_copy(
                update={"expected_revision": graph[target.task_id].revision}
            )

    async def observe_review(self, scope: dict, guard: Guard) -> dict:
        """读已批准的目标和上游。只返回事实，不改任务，不读取下游稿件。"""
        async with self.store._write_lock:
            graph = await self._graph()
            valid = await self._authorized_review(scope, graph)
            if valid is False:
                return checks.observation("revoked", graph, [])
            if valid is None:
                await guard()
                return checks.observation("unknown", graph, [])

        async def active() -> None:
            # 只复查有文件读取权限的引用。新下游只影响写入范围，提交前复核整张图。
            async with self.store._write_lock:
                for item in scope["items"]:
                    key = item["task_id"]
                    if await self.store.get(key) != graph[key]:
                        raise _StaleReview
                try:
                    identity = await asyncio.to_thread(workspace_identity, self.root)
                except (ValueError, OSError):
                    await guard()
                    raise _WorkspaceUnavailable from None
                if identity != scope["workspace_id"]:
                    raise _StaleReview
                await guard()

        changed = []
        unknown = False
        try:
            for node in scope["items"]:
                task = graph[node["task_id"]]
                result = await self._intact(task, active)
                if result is False:
                    changed.append(task.id)
                elif result is None:
                    unknown = True
            async with self.store._write_lock:
                valid = await self._authorized_review(scope, await self._graph())
                if valid is False:
                    raise _StaleReview
                await guard()
                if valid is None:
                    raise _WorkspaceUnavailable
        except _StaleReview:
            return checks.observation("revoked", graph, [])
        except _WorkspaceUnavailable:
            return checks.observation("unknown", graph, [])
        if changed:
            return checks.observation("unsatisfied", graph, changed)
        return checks.observation("unknown" if unknown else "satisfied", graph, [])

    async def apply_review(self, scope: dict, observation: dict, guard: Guard) -> bool:
        """在宿主记录本次观察后提交。若中断，可用同一观察继续已获准的更新。"""
        async with self.store._write_lock:
            graph = await self._graph()
            if not await self._authorized_review(scope, graph, observation):
                return False
            await guard()
            if observation["status"] == "unsatisfied":
                for key in observation["changed"]:
                    await self._invalidate(
                        key, graph, ticket=observation["ticket"], guard=guard
                    )
            return True

    async def grant(self, producer: TaskRef, consumer: TaskRef) -> Task:
        async with self.store._write_lock:
            graph = await self._graph()
            source = self._owned(producer, graph)
            target = self._owned(consumer, graph)
            if not target.delivery or target.delivery.workspace_id != workspace_id(
                self.root
            ):
                raise ValueError("请先在当前工作区为消费任务指定交付文件")
            pending = [source.id]
            visited = set()
            while pending:
                key = pending.pop()
                if key == target.id:
                    raise ValueError("任务不能循环引用")
                if key not in visited and key in graph:
                    visited.add(key)
                    pending.extend(
                        r.producer_id for r in graph[key].dependencies if not r.revoked
                    )
            if (
                source.status is not TaskStatus.COMPLETED
                or not source.delivery
                or not source.verified_run_id
                or not source.verified_version
                or not await self._review(source, graph)
            ):
                raise ValueError("上游结果尚未通过核验或版本已变化")
            if Path(source.delivery.requirement.path) == Path(
                target.delivery.requirement.path
            ):
                raise ValueError("生产任务与消费任务必须使用不同的交付文件")
            self._check_output(source, source.delivery.requirement.path, graph)
            self._check_output(target, target.delivery.requirement.path, graph)
            for key in visited:
                ancestor = graph[key].delivery
                if (
                    ancestor
                    and ancestor.requirement.csv_sum
                    and Path(ancestor.requirement.csv_sum.path)
                    == Path(target.delivery.requirement.path)
                ):
                    raise ValueError("消费任务不能覆盖上游已授权的输入文件")
            if any(
                r.producer_id == source.id and _matches(r, source)
                for r in target.dependencies
            ):
                return target
            edge = ResultGrant(
                grant_id=uuid4().hex,
                producer_id=source.id,
                run_id=source.verified_run_id,
                version=source.verified_version,
                artifact_id=source.verified_artifact_id,
                input_version=source.delivery.input_version,
            )
            refs = tuple(r for r in target.dependencies if r.producer_id != source.id)
            updated = _reopen(
                target,
                dependencies=(*refs, edge),
                review_required=target.review_required
                or target.status is TaskStatus.COMPLETED,
            )
            # 首次共享后，原会话也必须通过同一套提交检查。
            if not source.delivery.binding:
                guarded = source.model_copy(
                    update={
                        "delivery": source.delivery.model_copy(
                            update={"binding": uuid4().hex}
                        ),
                        "revision": source.revision + 1,
                        "updated_at": datetime.now(UTC),
                    }
                )
                await self._save(guarded, graph)
            await self._save(updated, graph)
            await self._invalidate(target.id, graph, descendants_only=True)
            return updated

    async def revoke(self, consumer: TaskRef, grant_id: str) -> Task:
        async with self.store._write_lock:
            graph = await self._graph()
            task = self._owned(consumer, graph)
            if not any(ref.grant_id == grant_id for ref in task.dependencies):
                raise KeyError("找不到授权")
            refs = tuple(
                ref.model_copy(update={"revoked": True})
                if ref.grant_id == grant_id
                else ref
                for ref in task.dependencies
            )
            if refs == task.dependencies:
                return task
            updated = _reopen(task, dependencies=refs)
            await self._save(updated, graph)
            await self._invalidate(task.id, graph, descendants_only=True)
            return updated

    async def revise(
        self,
        target: TaskRef,
        *,
        publish: bool,
        expected_input_version: str | None = None,
        exact_content: str | None = None,
        path: str | None = None,
    ) -> Task:
        """新请求显式确认文件、写入及发布，旧检查点继续绑定原要求。"""
        async with self.store._write_lock:
            graph = await self._graph()
            task = self._owned(target, graph)
            old = task.delivery
            previous = old.requirement if old else None
            if old and old.workspace_id != workspace_id(self.root):
                raise ValueError("工作区与原要求不符")
            if previous:
                if path and previous.path != path:
                    raise ValueError("请保留原交付路径")
                if publish and previous.publish is False:
                    raise ValueError("原任务禁止发布")
                path = previous.path
            if not path:
                raise ValueError("请指定工作区内的交付路径")
            rule = previous.csv_sum if previous else None
            if rule and old:
                if (
                    not expected_input_version
                    or exact_content is not None
                    or old.requirement.content_uncertain
                    or await self._input(old) != expected_input_version
                ):
                    raise ValueError("请核对 CSV 并确认当前输入版本")
            elif exact_content is None or expected_input_version is not None:
                raise ValueError("请提供本次确认的完整文稿")
            if not await self._review(task, graph, skip_self=True):
                raise ValueError("请先重新授权有效的上游结果")
            req = DeliveryRequirement(
                path=path,
                require_write=True,
                publish=publish,
                csv_sum=rule,
                exact_content=exact_content,
            )
            self._check_output(task, req.path, graph)
            initial, snapshot = await _inspect(self.root, req.path)
            if initial == "unknown":
                raise ValueError("无法核对交付文件")
            frozen = FrozenDelivery(
                binding=uuid4().hex,
                root_run_id=old.root_run_id if old else "",
                workspace_id=workspace_id(self.root),
                requirement=req,
                initial=initial,
                initial_version=snapshot.version if snapshot else None,
                input_version=expected_input_version,
            )
            updated = _reopen(task, delivery=frozen, review_required=False)
            await self._save(updated, graph)
            await self._invalidate(task.id, graph, descendants_only=True)
            return updated

    async def check_locked(
        self,
        task: Task,
        session: DeliverySession | None,
        *,
        final: bool = False,
        graph: dict[str, Task] | None = None,
    ) -> None:
        if (
            not session
            or not session.enforce_tasks
            or not session.enforce
            or session.plan
            or not task.delivery
            or task.delivery != session.frozen
            or task.owner_conversation_id != session.conversation_id
            or task.status is not TaskStatus.ACTIVE
            and not (
                final
                and task.status is TaskStatus.COMPLETED
                and task.verified_run_id == session.run_id
            )
        ):
            raise ToolNotApplied("交付授权或运行已过期，请继续当前已确认的任务")
        if not await self._review(task, graph or await self._graph()):
            raise ToolNotApplied("任务或上游版本已变化，请重新核验并授权")

    async def _check_path(
        self,
        path: str,
        run_id: str | None,
        conversation_id: str | None,
        *,
        final: bool = False,
    ) -> None:
        session = current_delivery.get()
        graph = await self._graph()
        matches = [
            t
            for t in graph.values()
            if t.delivery
            and t.delivery.binding
            and Path(t.delivery.requirement.path) == Path(path)
        ]
        if (
            len(matches) != 1
            or not session
            or session.run_id != run_id
            or session.conversation_id != conversation_id
        ):
            raise ToolNotApplied("该文件已绑定其他任务或当前授权已失效")
        await self.check_locked(matches[0], session, final=final, graph=graph)

    @asynccontextmanager
    async def commit(
        self,
        path: str,
        run_id: str | None,
        conversation_id: str | None,
        *,
        candidate: FileSnapshot | None = None,
        digest: str | None = None,
    ) -> AsyncIterator[None]:
        session = current_delivery.get()
        async with self.store._write_lock:
            if Path(path) not in self._protected and not (
                session and session.frozen.binding
            ):
                yield
                return
            await self._check_path(path, run_id, conversation_id)
            assert session
            req = session.frozen.requirement
            if digest and req.exact_content is not None:
                if digest != hashlib.sha256(req.exact_content.encode()).hexdigest():
                    raise ToolNotApplied("写入内容与本次确认的文稿不符")
            if candidate:
                if req.publish is not True or req.content_uncertain:
                    raise ToolNotApplied("当前版本没有发布授权")
                if req.match_final:
                    _, live = await _inspect(self.root, req.path)
                    if not live or live.version != candidate.version:
                        raise ToolNotApplied("发布前工作区文件已经变化")
                await session.validate_copy(candidate)
            yield

    async def approved_context(self, task: Task) -> bool:
        """只在该消费任务执行期间向模型提供仍有效的版本引用。"""
        session = current_delivery.get()
        if (
            not task.dependencies
            or task.review_required
            or not session
            or task.delivery != session.frozen
        ):
            return False
        try:
            async with self.store._write_lock:
                await self._check_path(
                    session.frozen.requirement.path,
                    session.run_id,
                    session.conversation_id,
                )
        except ToolNotApplied:
            return False
        return True

    async def check_final(self, session: DeliverySession) -> None:
        path = session.frozen.requirement.path
        if session.frozen.binding or Path(path) in self._protected:
            async with self.store._write_lock:
                await self._check_path(
                    path, session.run_id, session.conversation_id, final=True
                )
