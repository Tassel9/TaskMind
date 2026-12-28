"""Claim mutating tools after authorization. Replays inspect, never dispatch."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.models.types import ToolResult

from .base import BaseTool
from .builtin.shell import ShellCommandTool
from .builtin.write_file import WriteFileTool, text_digest
from .hooks import ToolExecutionContext
from .registry import ToolRegistry

if TYPE_CHECKING:
    from app.checkpoint import SQLiteCheckpointStore, ToolOperation

# Only host-owned readers bypass the mutation journal. In particular, a
# provider cannot opt a Shell/HTTP/MCP action in by naming it like a reader.
_READERS = {
    "app.agents_tools.AgentInboxTool",
    "app.agents_tools.WaitAgentTool",
    "app.tools.builtin.current_time.CurrentTimeTool",
    "app.tools.builtin.read_file.ReadFileTool",
    "app.tools.builtin.list_files.ListFilesTool",
    "app.tools.catalog.ToolSearchTool",
    "app.evidence.tools.EvidenceSearchTool",
    "app.evidence.tools.EvidenceReadTool",
    "app.task.tools.TaskGetTool",
    "app.task.tools.TaskListTool",
    "app.skills.tools.SkillReadTool",
    "app.skills.tools.SkillResourceReadTool",
    "app.memory.tools.MemoryReadTool",
    "app.memory.tools.MemoryListTool",
    "app.memory.tools.MemorySearchTool",
    "app.conversation.tools.HistoryReadTool",
    "app.conversation.tools.HistorySearchTool",
}


async def prepare_dispatch(
    tool: BaseTool,
    arguments: dict[str, Any],
    context: ToolExecutionContext,
) -> ToolResult | None:
    """Return a verified prior receipt, or None when dispatch is permitted."""
    from app.artifact.tools import ArtifactPublishTool

    metadata = context.metadata
    store: SQLiteCheckpointStore | None = metadata.get("operation_store")
    if store is None or f"{type(tool).__module__}.{type(tool).__name__}" in _READERS:
        return None
    if not context.run_id:
        raise ValueError("missing run ID for durable dispatch")
    workspace = relative = version = None
    if isinstance(tool, WriteFileTool):
        target, content = tool.prepare(arguments)
        workspace = str(tool.workspace_root)
        relative = target.relative_to(tool.workspace_root).as_posix()
        digest = text_digest(content)
    elif isinstance(tool, ArtifactPublishTool) and arguments.get("path") is not None:
        service = tool.service
        snapshot = await service.inspect_file(
            str(arguments["path"]), max_content_bytes=0
        )
        workspace = str(service.workspace_root)
        relative, digest, version = snapshot.path, snapshot.sha256, snapshot.version
        if metadata.get("expected_version", version) != version:
            raise ValueError("artifact version changed before dispatch")
        metadata["expected_version"] = version
    else:
        # Opaque calls are recorded conservatively. No raw payload or provider
        # credential is copied to the operation journal.
        digest = hashlib.sha256(
            json.dumps(arguments, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    operation, acquired = await store.claim_operation(
        run_id=context.run_id,
        call_id=context.tool_call.id,
        tool_name=context.tool_call.name,
        workspace=workspace,
        relative_path=relative,
        target_digest=digest,
        target_version=version,
        supported=workspace is not None,
    )
    metadata.update(
        operation_id=operation.operation_id,
        workspace=workspace,
        relative_path=relative,
        target_digest=digest,
        target_version=operation.target_version,
    )
    if acquired:
        metadata["operation_acquired"] = True
        return None
    metadata["operation_replayed"] = True
    try:
        receipt = await _read_receipt(tool, arguments, operation, version)
    except (ValueError, OSError) as exc:
        raise ValueError(
            "recovery_unverified: no matching durable receipt; verify before retry"
        ) from exc
    if operation.state == "unknown":
        await store.resolve_operation(operation.operation_id, receipt)
    return receipt.model_copy(update={"tool_call_id": context.tool_call.id})


async def reconcile_operations(
    registry: ToolRegistry, store: SQLiteCheckpointStore, run_id: str
) -> None:
    """Reconcile the whole recovery chain even if the model never retries.

    Read only host-owned evidence at the original destination. Never ask an
    external tool to infer success or treat a missing file as proof of failure.
    """
    from app.artifact.tools import ArtifactPublishTool

    for operation in await store.operations(run_id):
        if (
            operation.state != "unknown"
            or not operation.workspace
            or not operation.relative_path
            or not operation.target_version
            or operation.tool_name not in registry.names()
        ):
            continue
        tool = registry.get(operation.tool_name)
        if isinstance(tool, ArtifactPublishTool):
            root = tool.service.workspace_root
        elif isinstance(tool, (WriteFileTool, ShellCommandTool)):
            root = tool.workspace_root
        else:
            continue
        if root != Path(operation.workspace):
            continue
        try:
            receipt = await _read_receipt(tool, {}, operation, operation.target_version)
        except (ValueError, OSError):
            continue
        await store.resolve_operation(operation.operation_id, receipt)


async def _read_receipt(
    tool: BaseTool,
    arguments: dict[str, Any],
    operation: ToolOperation,
    version: str | None,
) -> ToolResult:
    from app.artifact.service import snapshot_file
    from app.artifact.tools import ArtifactPublishTool

    output = None
    if isinstance(tool, (WriteFileTool, ShellCommandTool)) and operation.relative_path:
        current = await asyncio.to_thread(
            snapshot_file,
            tool.workspace_root,
            operation.relative_path,
            max_content_bytes=0,
        )
        if (
            current.version == operation.target_version
            and current.sha256 == operation.target_digest
        ):
            output = {"path": current.path}
            if "content" in arguments:
                output["characters"] = len(arguments["content"])
    elif isinstance(tool, ArtifactPublishTool) and operation.relative_path:
        service = tool.service
        artifact = await service.store.get_by_operation(operation.operation_id)
        if (
            artifact is not None
            and artifact.run_id == operation.run_id
            and artifact.source_path == operation.relative_path
            and artifact.source_version == operation.target_version == version
            and artifact.sha256 == operation.target_digest
        ):
            await service.readback(artifact, max_content_bytes=0)
            output = artifact.public_dict()
    if output is None:
        raise ValueError("no matching durable receipt")
    return operation.result or ToolResult(
        tool_call_id=operation.call_id,
        tool_name=operation.tool_name,
        success=True,
        output=json.dumps(output, ensure_ascii=False, separators=(",", ":")),
        duration_ms=0,
    )
