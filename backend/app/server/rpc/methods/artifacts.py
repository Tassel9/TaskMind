"""Artifact metadata and workspace-scoped desktop file actions."""

from __future__ import annotations

import asyncio
import base64
import re
from pathlib import Path
from typing import Any

from app.artifact import Artifact, ArtifactKind, ArtifactService
from app.artifact.service import ArtifactDigestMismatch
from app.artifact.workspace import save_to_workspace

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, RESOURCE_NOT_FOUND, JsonRpcError, RpcErrorCode
from .profile import _session
from .uploads import _readable

_ARTIFACT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_MAX_LIST_LIMIT = 200
_PREVIEW_LIMIT = 8 * 1024 * 1024
_TEXT_LIMIT = 160_000
_IMAGES = {
    ".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".gif": "gif",
    ".webp": "webp", ".bmp": "bmp",
}


async def artifact_list(
    params: dict[str, Any], ctx: RpcContext
) -> dict[str, Any]:
    run_id = params.get("run_id")
    conversation_id = params.get("conversation_id")
    if run_id is not None and (not isinstance(run_id, str) or not run_id):
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "run_id must be a string")
    if conversation_id is not None and (
        not isinstance(conversation_id, str) or not conversation_id
    ):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS, "conversation_id must be a string"
        )
    limit = params.get("limit")
    if limit is None:
        limit = 50
    if (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or limit <= 0
        or limit > _MAX_LIST_LIMIT
    ):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            f"limit must be an int between 1 and {_MAX_LIST_LIMIT}",
        )

    store = ctx.application.artifact_store
    if store is None:
        return {"artifacts": [], "count": 0}
    artifacts = await store.list(
        run_id=run_id, conversation_id=conversation_id, limit=limit
    )
    payload = [artifact.public_dict() for artifact in artifacts]
    return {"artifacts": payload, "count": len(payload)}


async def artifact_get(
    params: dict[str, Any], ctx: RpcContext
) -> dict[str, Any]:
    artifact_id = params.get("id")
    if not isinstance(artifact_id, str) or not _ARTIFACT_ID_RE.fullmatch(
        artifact_id
    ):
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "id is required")

    store = ctx.application.artifact_store
    if store is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "artifact not found")
    artifact = await store.get(artifact_id)
    if artifact is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "artifact not found")
    return {"artifact": artifact.public_dict()}


def _preview(service: ArtifactService, artifact: Artifact) -> dict[str, Any]:
    name = artifact.filename or ""
    suffix = Path(name).suffix.lower()
    if artifact.size_bytes > _PREVIEW_LIMIT:
        return {"kind": "too_large"}
    raw = service.read_managed(artifact, max_content_bytes=_PREVIEW_LIMIT).content
    if raw is None:
        return {"kind": "too_large"}
    if suffix in _IMAGES:
        return {
            "kind": "image", "format": _IMAGES[suffix],
            "data": base64.b64encode(raw).decode("ascii"),
        }
    readable = _readable(name, raw)
    if readable is None:
        return {"kind": "unsupported"}
    text = readable.decode("utf-8-sig")
    if suffix in {".pdf", ".docx", ".xlsx", ".pptx", ".tiff", ".tif"}:
        kind = "extracted"
    elif suffix in {".md", ".markdown", ".mdown"}:
        kind = "markdown"
    else:
        kind = "text"
    return {
        "kind": kind, "text": text[:_TEXT_LIMIT], "truncated": len(text) > _TEXT_LIMIT
    }


async def _file_action(
    params: dict[str, Any], ctx: RpcContext, *, save: bool
) -> dict[str, Any]:
    session = _session(ctx)
    if not session:
        raise JsonRpcError(INVALID_STATE, "请在桌面主窗口查看或保存文件。")
    file_id = params.get("id")
    if (
        set(params) != {"id", "workspace_root"}
        or not isinstance(file_id, str)
        or not _ARTIFACT_ID_RE.fullmatch(file_id)
    ):
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "请检查文件编号和工作区。")
    root = ctx.application.workspace_root

    def check_session() -> None:
        if _session(ctx) != session or params["workspace_root"] != str(root):
            raise JsonRpcError(INVALID_STATE, "工作区已变更，请重新打开文件。")

    check_session()
    service = ctx.application.artifact_service
    artifact = await service.store.get(file_id) if service else None
    if not service or not artifact or artifact.kind is not ArtifactKind.FILE:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "找不到已发布的文件。")
    if service.workspace_root != root:
        raise JsonRpcError(INVALID_STATE, "文件与当前工作区不匹配。")
    check_session()
    try:
        if save:
            # Serialize name selection and commit within this workspace.
            async with service.export_lock:
                path, created = await asyncio.to_thread(
                    save_to_workspace, service, artifact, check_session
                )
            result = {"path": path, "created": created}
        else:
            result = await asyncio.to_thread(_preview, service, artifact)
    except ArtifactDigestMismatch:
        raise JsonRpcError(INVALID_STATE, "文件内容与发布记录不符。") from None
    except FileNotFoundError:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "找不到文件或工作区。") from None
    except (ValueError, OSError, RuntimeError):
        action = "保存" if save else "预览"
        raise JsonRpcError(
            INVALID_STATE, f"无法{action}文件，请检查文件和工作区权限。"
        ) from None
    check_session()
    return result


async def artifact_preview(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    return await _file_action(params, ctx, save=False)


async def artifact_save(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    return await _file_action(params, ctx, save=True)


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("artifact.list", artifact_list)
    dispatcher.register("artifact.get", artifact_get)
    dispatcher.register("artifact.preview", artifact_preview)
    dispatcher.register("artifact.save", artifact_save)
