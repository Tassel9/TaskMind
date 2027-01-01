"""Desktop-only uploads to the current workspace, with readable text copies."""

from __future__ import annotations

import asyncio
import base64
import os
import re
import secrets
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.sandbox.windows import is_protected_output

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, JsonRpcError, RpcErrorCode
from .profile import _session

_MAX_BYTES = 8 * 1024 * 1024
_MAX_FILES = 8
_BINARY = {
    ".pdf",
    ".docx",
    ".xlsx",
    ".pptx",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".tiff",
    ".tif",
}
_INVALID_NAME = re.compile(
    r'[/\\:*?"<>|\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]'
    r"|^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³]) *(?:\.|$)",
    re.IGNORECASE,
)


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    name: str = Field(min_length=1, max_length=120)
    data: str = Field(max_length=4 * ((_MAX_BYTES + 2) // 3))


class _Upload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    workspace_root: str
    files: list[_File] = Field(min_length=1, max_length=_MAX_FILES)
    vision_target: str | None = Field(default=None, min_length=1, max_length=512)


def _decode(files: list[_File]) -> list[tuple[str, bytes]]:
    decoded = []
    remaining = _MAX_BYTES
    for item in files:
        name = item.name
        if (
            name != name.strip()
            or name.startswith(".")
            or name.endswith(".")
            or len(name.encode("utf-8")) > 245
            or _INVALID_NAME.search(name)
            or is_protected_output(name)
        ):
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "请检查附件的文件名。")
        raw = base64.b64decode(item.data, validate=True)
        remaining -= len(raw)
        if remaining < 0:
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "附件合计不能超过 8 MiB。")
        decoded.append((name, raw))
    return decoded


def _readable(name: str, data: bytes) -> bytes | None:
    """Return original UTF-8 bytes, a UTF-8 copy, or None for opaque files."""
    suffix = Path(name).suffix.lower()
    if suffix not in _BINARY:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            with suppress(UnicodeError):
                return data.decode("utf-16").encode()
        if b"\x00" in data:
            return None
        try:
            data.decode("utf-8")
            return data
        except UnicodeError:
            with suppress(UnicodeError):
                return data.decode("gb18030").encode()
        return None

    # Parse untrusted binary formats outside the Host, without a shell, project
    # import paths, or a user-supplied pathname. OCR / PDF support is optional.
    worker = Path(__file__).with_name("_extract_upload.py")
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(worker), suffix],
            input=data,
            cwd=worker.parent,
            env={
                key: value
                for key, value in os.environ.items()
                if key.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=8,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as _error:
        return None
    return result.stdout or None


def _check_session(ctx: RpcContext, session: str, root: Path) -> None:
    if _session(ctx) != session or root != ctx.application.workspace_root:
        raise JsonRpcError(INVALID_STATE, "连接或工作区已变更，请重新发送附件。")


def _check_directory(folder: Path) -> None:
    if folder.is_symlink() or folder.is_junction() or folder.resolve() != folder:
        raise OSError("unsafe upload directory")


def _save(
    ctx: RpcContext, session: str, root: Path,
    decoded: list[tuple[str, bytes]], recognized: dict[int, bytes],
) -> list[dict[str, str | None]]:
    prepared = []
    for i, (name, raw) in enumerate(decoded):
        _check_session(ctx, session, root)
        text = recognized[i] if i in recognized else _readable(name, raw)
        prepared.append((name, raw, text))
    _check_session(ctx, session, root)

    uploads = root / "uploads"
    _check_directory(uploads)
    uploads.mkdir(mode=0o700, parents=True, exist_ok=True)
    created: list[Path] = []
    items = []
    try:
        for name, raw, text in prepared:
            _check_session(ctx, session, root)
            _check_directory(uploads)
            folder = uploads / secrets.token_hex(8)
            folder.mkdir(mode=0o700)
            created.append(folder)
            original = folder / name
            copies = [(original, raw)]
            readable = original if text is not None else None
            if text is not None and text is not raw:
                readable = folder / (name + ".txt")
                copies.append((readable, text))
            for path, data in copies:
                _check_directory(folder)
                with path.open("xb") as output:
                    created.append(path)
                    output.write(data)
            items.append(
                {
                    "path": original.relative_to(root).as_posix(),
                    "text_path": readable.relative_to(root).as_posix()
                    if readable
                    else None,
                }
            )
        _check_session(ctx, session, root)
        return items
    except Exception:
        for path in reversed(created):
            with suppress(OSError, RuntimeError):
                _check_directory(path.parent)
                if path.parent == uploads:
                    path.rmdir()
                else:
                    path.unlink()
        raise


async def _upload(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    session = _session(ctx)
    if session is None:
        raise JsonRpcError(INVALID_STATE, "请在本机桌面主窗口上传附件。")
    root = ctx.application.workspace_root
    try:
        request = _Upload.model_validate(params)
        if request.workspace_root != str(root):
            raise JsonRpcError(INVALID_STATE, "工作区已变更，请重新发送附件。")
        decoded = await asyncio.to_thread(_decode, request.files)
        recognized = {}
        if request.vision_target:
            reader = ctx.application.image_reader
            if request.vision_target != " / ".join(reader.target()):
                raise JsonRpcError(INVALID_STATE, "识别模型已变更，请重新确认。")
            for i, (name, data) in enumerate(decoded):
                if Path(name).suffix.lower() in {
                    ".png", ".jpg", ".jpeg", ".webp", ".gif",
                }:
                    _check_session(ctx, session, root)
                    try:
                        recognized[i] = await reader.attachment(data)
                    except ValueError:
                        raise JsonRpcError(
                            INVALID_STATE,
                            "图片识别失败，请检查视觉模型与图片格式，单张上限 4 MiB。",
                        ) from None
        items = await asyncio.to_thread(_save, ctx, session, root, decoded, recognized)
    except ValueError:
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS, "请检查附件名称、数量、大小及编码。"
        ) from None
    except (OSError, RuntimeError) as _error:
        raise JsonRpcError(
            INVALID_STATE, "无法保存附件，请检查工作区路径和写入权限。"
        ) from None
    return {"files": items}


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("workspace.upload", _upload)
