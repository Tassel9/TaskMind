"""仅允许写入 TaskMind 工作区的 UTF-8 文本工具。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.models.types import ToolDefinition
from app.run_scope import ensure_active

from ..base import BaseTool, ToolNotApplied
from ..hooks import ToolExecutionContext
from ._workspace import resolve_workspace_path, workspace_root_path


class WriteFileTool(BaseTool):
    def __init__(self, workspace_root: str | Path | None = None) -> None:
        self._workspace_root = workspace_root_path(workspace_root)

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
        await asyncio.to_thread(_write_utf8_file, target, content)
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
        if store is None:
            result = await self.execute(arguments)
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
    """Match Python's native newline conversion on the write_file path."""
    return hashlib.sha256(content.replace("\n", os.linesep).encode()).hexdigest()


def _stage(fd: int, content: str) -> None:
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _write_utf8_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
