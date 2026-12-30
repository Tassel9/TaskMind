"""Run 级文件核验。只读检查器不调用模型，也不派发工具。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from app.artifact import (
    ArtifactPublishTool,
    ArtifactService,
    FileSnapshot,
    snapshot_file,
)
from app.models.types import AgentMode
from app.tools.base import ToolNotApplied
from app.tools.builtin.shell import ShellCommandTool
from app.tools.builtin.write_file import WriteFileTool

from .csv_sum import MAX_REPORT, check_sum, read_source
from .models import (
    DeliveryRequirement,
    FrozenDelivery,
    TaskDecision,
    VerificationCheck,
    VerificationReport,
    VerificationStatus,
    workspace_id,
)
from .parser import parse_csv_task, parse_delivery_requirement

if TYPE_CHECKING:
    from app.checkpoint import RunCheckpoint, SQLiteCheckpointStore, ToolOperation
    from app.task import FileTaskStore
    from app.tools.hooks import ToolExecutionContext
    from app.tools.registry import ToolRegistry

logger = logging.getLogger("taskmind.verification")
MET = VerificationStatus.SATISFIED
UNMET = VerificationStatus.UNSATISFIED
UNKNOWN = VerificationStatus.UNKNOWN

# 每个运行协程独立，子任务中对子工具的等待仍共享同一个核验边界。
current_delivery: ContextVar[DeliverySession | None] = ContextVar(
    "taskmind_delivery", default=None
)


async def _inspect(
    root: Path | None, path: str, *, max_content_bytes: int = 0
) -> tuple[str, FileSnapshot | None]:
    if root is None:
        return "unknown", None
    try:
        snapshot = await asyncio.to_thread(
            snapshot_file, root, path, max_content_bytes=max_content_bytes
        )
        if Path(snapshot.path) != Path(path):
            return "unknown", None
        return "present", snapshot
    except FileNotFoundError:
        return "missing", None
    except (ValueError, OSError, RuntimeError):
        return "unknown", None


@dataclass(slots=True)
class DeliverySession:
    run_id: str
    conversation_id: str | None
    frozen: FrozenDelivery
    root: Path | None
    artifacts: ArtifactService | None
    checkpoints: SQLiteCheckpointStore | None
    enforce: bool
    enforce_tasks: bool
    plan: bool
    send_requirement: bool = False
    small_csv: bool = False
    writes: set[tuple[str, str | None]] = field(default_factory=set)
    failed_write: bool = False
    decisions: list[TaskDecision] = field(default_factory=list)
    attested: dict[str, FileTaskStore] = field(default_factory=dict)
    attested_steps: dict[str, set[str]] = field(default_factory=dict)

    @classmethod
    async def bind(
        cls,
        *,
        run_id: str,
        conversation_id: str | None,
        user_input: str,
        registry: ToolRegistry,
        checkpoints: SQLiteCheckpointStore | None,
        recovery: RunCheckpoint | None,
        requirement: DeliveryRequirement | None,
        continuing: FrozenDelivery | None,
        mode: AgentMode,
        enforce: bool,
        enforce_tasks: bool,
    ) -> DeliverySession | None:
        frozen = recovery.delivery if recovery else continuing
        send_requirement = bool(frozen or requirement)
        if recovery:
            if requirement and (not frozen or frozen.requirement != requirement):
                raise ValueError("recovery cannot change the original delivery goal")
            user_input = recovery.user_message.content or ""
        requirement = (
            frozen.requirement
            if frozen
            else requirement or parse_delivery_requirement(user_input)
        )
        if not requirement:
            return None
        if (
            not frozen
            and not requirement.csv_sum
            and not requirement.content_uncertain
            and requirement.exact_content is None
            and parse_csv_task(user_input)
        ):
            # Older clients may identify the output without specifying how to
            # check its contents. A write receipt alone cannot verify the sum.
            requirement = requirement.model_copy(update={"content_uncertain": True})
        publisher = (
            registry.get("artifact_publish")
            if "artifact_publish" in registry.names()
            else None
        )
        service = (
            publisher.service if isinstance(publisher, ArtifactPublishTool) else None
        )
        writer = (
            registry.get("write_file") if "write_file" in registry.names() else None
        )
        root = service.workspace_root if service else None
        if isinstance(writer, WriteFileTool):
            root = (
                writer.workspace_root if root in (None, writer.workspace_root) else None
            )
        if "run_shell_command" in registry.names():
            shell = registry.get("run_shell_command")
            if isinstance(shell, ShellCommandTool):
                if (
                    root is None
                    and not service
                    and not isinstance(writer, WriteFileTool)
                ):
                    root = shell.workspace_root
                elif root != shell.workspace_root:
                    root = None
        source = None
        if frozen is None:
            # 旧版本中断记录缺少当时初态，恢复时不能把现状当作初态。
            initial, snapshot = (
                ("unknown", None)
                if recovery
                else await _inspect(root, requirement.path)
            )
            source = (
                await asyncio.to_thread(read_source, root, requirement.csv_sum)
                if requirement.csv_sum and not recovery
                else None
            )
            frozen = FrozenDelivery(
                root_run_id=recovery.run_id if recovery else run_id,
                workspace_id=workspace_id(root) if root else None,
                requirement=requirement,
                initial=initial,
                initial_version=snapshot.version if snapshot else None,
                input_version=source.version if source else None,
            )
        return cls(
            run_id=run_id,
            conversation_id=conversation_id,
            frozen=frozen,
            root=root,
            artifacts=service,
            checkpoints=checkpoints,
            enforce=enforce,
            enforce_tasks=enforce_tasks,
            plan=mode is AgentMode.PLAN,
            send_requirement=send_requirement,
            small_csv=bool(
                source and source.content and len(source.content) <= 4096
            ),
        )

    def validate_report_write(self, target: Path) -> None:
        req = self.frozen.requirement
        if not self.root or not req.csv_sum:
            raise ToolNotApplied("无法确认报告工作区")
        if target == self.root / req.csv_sum.path:
            raise ToolNotApplied("已确认的 CSV 输入只允许读取")
        if (
            target == self.root / req.path
            and req.create
            and self.frozen.initial != "missing"
        ):
            raise ToolNotApplied("要求新建报告，无法确认目标路径为空")

    async def validate_copy(self, copy: FileSnapshot) -> None:
        """Check the staged, immutable candidate before its receipt is committed."""
        if Path(copy.path) != Path(self.frozen.requirement.path):
            raise ToolNotApplied("待发布文件与确认的报告来源不符")
        if not self.root or workspace_id(self.root) != self.frozen.workspace_id:
            raise ToolNotApplied("无法确认原工作区")
        req = self.frozen.requirement
        if req.create and self.frozen.initial != "missing":
            raise ToolNotApplied("运行前的目标路径并非已确认的空路径")
        if req.require_write or req.create:
            if (copy.sha256, copy.version) not in self.writes:
                operations = (
                    await self.checkpoints.operations(self.run_id)
                    if self.checkpoints
                    else ()
                )
                if not any(
                    self._confirmed_write(op)
                    and op.target_digest == copy.sha256
                    and op.target_version == copy.version
                    for op in operations
                ):
                    raise ToolNotApplied("缺少与报告版本相符的本次写入凭证")
        if not req.csv_sum:
            if (
                req.exact_content is None
                or copy.sha256 != hashlib.sha256(req.exact_content.encode()).hexdigest()
            ):
                raise ToolNotApplied("发布内容与本次确认的文稿不符")
            return
        checks = await asyncio.to_thread(check_sum, self.root, self.frozen, copy)
        for check in checks:
            if check.status != MET:
                raise ToolNotApplied(check.detail)

    def _confirmed_write(self, operation: ToolOperation) -> bool:
        return bool(
            operation.tool_name in {"write_file", "run_shell_command"}
            and operation.state == "confirmed"
            and operation.workspace
            and workspace_id(operation.workspace) == self.frozen.workspace_id
            and operation.relative_path
            and Path(operation.relative_path) == Path(self.frozen.requirement.path)
        )

    def constrain_import(self, context: ToolExecutionContext) -> None:
        req = self.frozen.requirement
        context.metadata["expected_path"] = self.root / req.path if self.root else None
        if req.exact_content is not None:
            context.metadata["expected_sha256"] = hashlib.sha256(
                req.exact_content.encode()
            ).hexdigest()

    def record_write(self, context: ToolExecutionContext, success: bool) -> None:
        """无 Checkpoint 的嵌入式运行也须匹配真实工具产生的写入凭证。"""

        if context.run_id != self.run_id or context.tool_call.name not in (
            "write_file",
            "run_shell_command",
        ):
            return
        if not success:
            self.failed_write = True
            return
        data = context.metadata
        if (
            data.get("target_digest")
            and data.get("relative_path")
            and data.get("workspace")
            and workspace_id(data["workspace"]) == self.frozen.workspace_id
            and Path(data["relative_path"]) == Path(self.frozen.requirement.path)
        ):
            self.writes.add((data["target_digest"], data.get("target_version")))

    async def verify(self) -> VerificationReport:
        """每次提交 Task 和最终回答前独立回读，异常保留为待核实。"""

        try:
            return await self._verify()
        except Exception as exc:
            logger.warning("Delivery evidence unavailable run=%s: %s", self.run_id, exc)
            return VerificationReport(
                status=UNKNOWN,
                path=self.frozen.requirement.path,
                checks=(
                    VerificationCheck(
                        name="evidence", status=UNKNOWN, detail="核验凭证暂不可用"
                    ),
                ),
            )

    async def _verify(self) -> VerificationReport:
        req = self.frozen.requirement
        checks: list[VerificationCheck] = []
        preview = MAX_REPORT if req.csv_sum else 0

        def add(name: str, status: VerificationStatus, detail: str) -> None:
            checks.append(VerificationCheck(name=name, status=status, detail=detail))

        if not self.root or workspace_id(self.root) != self.frozen.workspace_id:
            add("workspace", UNKNOWN, "无法确认原工作区")
            return VerificationReport(
                status=UNKNOWN, path=req.path, checks=tuple(checks)
            )

        run_ids = (self.run_id,)
        writes = set(self.writes)
        operation_ids: list[str] = []
        if self.checkpoints:
            run_ids = await self.checkpoints.chain_run_ids(self.run_id)
            for operation in await self.checkpoints.operations(self.run_id):
                if operation.tool_name not in {
                    "write_file",
                    "artifact_publish",
                    "run_shell_command",
                }:
                    continue
                if not operation.relative_path or Path(operation.relative_path) != Path(
                    req.path
                ):
                    continue
                operation_ids.append(operation.operation_id)
                if operation.state == "unknown":
                    add("operation", UNKNOWN, "操作已派发，结果待核实")
                if self._confirmed_write(operation):
                    writes.add((operation.target_digest, operation.target_version))

        artifacts = []
        if self.artifacts:
            for rid in run_ids:
                artifacts.extend(
                    await self.artifacts.store.list(
                        run_id=rid,
                        conversation_id=self.conversation_id,
                        limit=-1,
                    )
                )
        artifacts.sort(key=lambda item: item.created_at, reverse=True)
        final = artifacts[0] if artifacts else None
        copy = None
        if req.publish is False:
            add(
                "publication",
                UNMET if final else MET,
                "额外发布了交付物" if final else "未发布交付物",
            )
        elif req.publish or final:
            if not self.artifacts:
                add("publication", UNKNOWN, "无法查询发布记录")
            elif not final:
                add("publication", UNMET, "没有发布记录")
            elif not final.source_path or not final.source_version:
                add("publication", UNKNOWN, "末次发布缺少来源凭证")
            elif Path(final.source_path) != Path(req.path):
                add("publication", UNMET, "末次发布来源路径与要求不符")
            elif len(artifacts) > 1 and artifacts[1].created_at == final.created_at:
                add("publication", UNKNOWN, "无法区分末次发布对象")
            else:
                try:
                    copy = await self.artifacts.readback(
                        final, max_content_bytes=preview
                    )
                except (ValueError, OSError):
                    add("publication", UNKNOWN, "托管副本缺失或校验异常")
                else:
                    add("publication", MET, "已从指定路径发布并回读托管副本")
        # 先读托管副本，最后重新打开工作区文件，覆盖同批后续写入。
        snapshot_only = bool(req.publish and not req.match_final)
        state, current = await _inspect(self.root, req.path, max_content_bytes=preview)
        if not snapshot_only:
            if current:
                add("file", MET, "已回读工作区文件")
            elif state == "missing":
                add("file", UNMET, "工作区未找到指定文件")
            else:
                add("file", UNKNOWN, "工作区文件无法回读")
        if current and copy and not snapshot_only:
            same = copy.sha256 == current.sha256 and copy.version == current.version
            add(
                "version",
                MET if same else UNMET,
                "副本对应最终文件版本" if same else "副本与最终文件版本不一致",
            )
        target = copy if snapshot_only else current
        if req.create:
            if self.frozen.initial == "present":
                add("create", UNMET, "用户要求新建，运行前文件已存在")
            elif self.frozen.initial == "unknown":
                add("create", UNKNOWN, "运行前文件状态未知")
            else:
                add("create", MET, "运行前目标路径为空")
        if req.create or req.require_write:
            witnessed = target and any(
                digest == target.sha256 and (not version or version == target.version)
                for digest, version in writes
            )
            if witnessed:
                add("write", MET, "本次写入凭证与文件相符")
            else:
                add("write", UNKNOWN, "缺少与该版本相符的写入凭证")
        if req.exact_content is not None:
            expected = hashlib.sha256(req.exact_content.encode()).hexdigest()
            if target:
                matches = target.sha256 == expected
                add(
                    "content",
                    MET if matches else UNMET,
                    "内容逐字节相符" if matches else "内容与指定文本不符",
                )
            else:
                add("content", UNKNOWN, "无法核对指定文本")
        if req.csv_sum:
            # Hash and version checks above establish equivalence for a current
            # publication. Always judge the managed bytes when a copy exists.
            checks.extend(
                await asyncio.to_thread(
                    check_sum, self.root, self.frozen, copy or current
                )
            )
        if req.content_uncertain:
            add("scope", UNKNOWN, "其他内容或质量要求需另行确认")
        states = {check.status for check in checks}
        return VerificationReport(
            status=UNMET if UNMET in states else UNKNOWN if UNKNOWN in states else MET,
            path=req.path,
            checks=tuple(checks),
            artifact_id=final.id if final else None,
            extra_artifact_ids=tuple(item.id for item in artifacts[1:]),
            file_version=target.version if target else None,
            sha256=target.sha256 if target else None,
            operation_ids=tuple(operation_ids),
            task_decisions=tuple(self.decisions),
        )
