"""仅允许写入 TaskMind 工作区的 UTF-8 文本工具。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.models.types import ToolDefinition
from app.run_scope import ensure_active

from ..base import BaseTool, ToolNotApplied
from ..hooks import ToolExecutionContext
from ._workspace import resolve_workspace_path, workspace_root_path

if TYPE_CHECKING:
    from app.task.dependencies import TaskDependencies


class WriteFileTool(BaseTool):
    def __init__(self, workspace_root: str | Path | None = None) -> None:
        self._workspace_root = workspace_root_path(workspace_root)
        self.dependencies: TaskDependencies | None = None

    @property
    def workspace_root(self) -> Path:
        return self._workspace_root

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="write_file",
            description="Write UTF-8 text to a file inside the local workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path relative to the workspace.",
                    },
                    "content": {
                        "type": "string",
                        "description": "Complete text content to write.",
                    },
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            strict=True,
            closing_allowed=True,
        )

    def prepare(self, arguments: dict[str, Any]) -> tuple[Path, str]:
        relative_path = arguments.get("path")
        content = arguments.get("content")
        if not isinstance(relative_path, str) or not relative_path:
            raise ValueError("'path' must be a non-empty string")
        if not isinstance(content, str):
            raise ValueError("'content' must be a string")

        from app.sandbox.windows import is_protected_output

        target = resolve_workspace_path(self._workspace_root, relative_path)
        if is_protected_output(relative_path) or is_protected_output(
            target.relative_to(self._workspace_root).as_posix()
        ):
            raise ValueError("禁止写入自动加载的配置或受保护文件")
        return target, content

    async def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        target, content = self.prepare(arguments)
        relative = target.relative_to(self.workspace_root).as_posix()
        guard = (
            self.dependencies.commit(relative, None, None)
            if self.dependencies
            else nullcontext()
        )
        async with guard:
            return await self._write(target, content)

    async def _write(self, target: Path, content: str) -> dict[str, Any]:
        writing = asyncio.create_task(
            asyncio.to_thread(_write_utf8_file, target, content)
        )
        try:
            await asyncio.shield(writing)
        except asyncio.CancelledError:
            with suppress(Exception):
                await writing
            raise
        return {
            "path": target.relative_to(self._workspace_root).as_posix(),
            "characters": len(content),
        }

    async def execute_with_context(
        self, arguments: dict[str, Any], context: ToolExecutionContext
    ) -> dict[str, Any]:
        from app.artifact.service import file_version
        from app.verification.session import current_delivery

        target, content = self.prepare(arguments)
        relative = target.relative_to(self.workspace_root).as_posix()
        delivery = current_delivery.get()
        if delivery and delivery.enforce and delivery.frozen.requirement.csv_sum:
            delivery.validate_report_write(target)
        digest = text_digest(content)
        metadata = context.metadata
        store = metadata.get("operation_store")
        guard = (
            self.dependencies.commit(
                relative, context.run_id, context.conversation_id, digest=digest
            )
            if self.dependencies
            else nullcontext()
        )
        if store is None:
            async with guard:
                result = await self._write(target, content)
                version = file_version(target.stat(), digest)
        else:
            if (
                relative != metadata["relative_path"]
                or digest != metadata["target_digest"]
            ):
                raise ToolNotApplied("write target changed before staging")
            # The same-directory rename preserves file identity. Persist that
            # identity *before* the rename so a process exit immediately after
            # replacement can be reconciled without writing the file again.
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=".taskmind-", dir=target.parent)
            staged = Path(name)
            try:
                writing = asyncio.create_task(asyncio.to_thread(_stage, fd, content))
                try:
                    await asyncio.shield(writing)
                except asyncio.CancelledError:
                    with suppress(Exception):
                        await writing
                    raise
                version = file_version(staged.stat(), digest)
                await store.stage_write(metadata["operation_id"], version)
                async with guard:
                    if (
                        resolve_workspace_path(self.workspace_root, relative) != target
                        or file_version(staged.stat(), digest) != version
                    ):
                        raise ToolNotApplied("write target changed while staging")
                    # No await between the last cancellation point and commit.
                    ensure_active()
                    os.replace(staged, target)
            finally:
                staged.unlink(missing_ok=True)
            result = {"path": relative, "characters": len(content)}
        metadata.update(
            workspace=str(self.workspace_root),
            relative_path=relative,
            target_digest=digest,
            target_version=version,
        )
        return result


def text_digest(content: str) -> str:
    """操作凭证与实际写入共用换行规则，用户逐字确认的稿件保留原始字节。"""
    data = content if _verbatim() else content.replace("\n", os.linesep)
    return hashlib.sha256(data.encode()).hexdigest()


def _verbatim() -> bool:
    from app.verification.session import current_delivery

    session = current_delivery.get()
    return bool(
        session
        and session.frozen.binding
        and session.frozen.requirement.exact_content is not None
    )


def _stage(fd: int, content: str) -> None:
    with os.fdopen(
        fd, "w", encoding="utf-8", newline="" if _verbatim() else None
    ) as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _write_utf8_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="" if _verbatim() else None)
