"""ArtifactService：publish file/url + 管理 managed artifact 目录 + 广播。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import os
import re
import stat
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.parse import urlsplit

from app.tools.builtin._workspace import (
    resolve_workspace_path,
    workspace_root_path,
)

from .models import Artifact, ArtifactKind
from .store import SQLiteArtifactStore

if TYPE_CHECKING:
    from app.task.dependencies import TaskDependencies

logger = logging.getLogger("taskmind.artifact")

# V1 单文件上限：100 MB（用 mock 测试边界，不真的生成大文件）。
MAX_ARTIFACT_BYTES = 100 * 1024 * 1024
_CHUNK_SIZE = 1024 * 1024
_CONTENT_LIMIT = 1024 * 1024
_UNSAFE_FILENAME_RE = re.compile(r"[\x00-\x1f\x7f/\\]")
_ARTIFACT_ID_RE = re.compile(r"^[0-9a-f]{32}$")

Broadcaster = Callable[[str, Any], Awaitable[None]]


class ArtifactTooLargeError(ValueError):
    """publish 的文件超过单文件上限。"""


class ArtifactDigestMismatch(ValueError):
    """托管副本已成功读回，但摘要或长度与发布凭证不一致。"""


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    path: str
    version: str
    sha256: str
    size_bytes: int
    content: bytes | None


def file_version(stat: os.stat_result, sha256: str) -> str:
    """Detect same-byte replacements as well as changes to the contents."""

    identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    return hashlib.sha256(f"{identity}:{sha256}".encode()).hexdigest()


def _check_open_file(source: Path, stream: BinaryIO) -> os.stat_result:
    opened = os.fstat(stream.fileno())
    if (
        not stat.S_ISREG(opened.st_mode)
        or source.resolve(strict=True) != source
        or not os.path.samestat(source.stat(), opened)
    ):
        raise ValueError("artifact source changed during open")
    return opened


def _read_snapshot(
    source: Path,
    relative_path: str,
    *,
    max_content_bytes: int,
    destination: BinaryIO | None = None,
) -> FileSnapshot:
    """Hash and optionally copy the same open file, with a bounded preview."""

    if not stat.S_ISREG(source.stat().st_mode):
        raise ValueError("artifact path must reference a regular file")
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as stream:
        before = _check_open_file(source, stream)
        if before.st_size > MAX_ARTIFACT_BYTES:
            raise ArtifactTooLargeError("artifact exceeds size limit")
        content = bytearray() if before.st_size <= max_content_bytes else None
        while block := stream.read(_CHUNK_SIZE):
            size += len(block)
            if size > MAX_ARTIFACT_BYTES:
                raise ArtifactTooLargeError("artifact exceeds size limit")
            digest.update(block)
            if destination is not None:
                destination.write(block)
            if content is not None:
                if size <= max_content_bytes:
                    content.extend(block)
                else:
                    content = None
        after = _check_open_file(source, stream)
    sha256 = digest.hexdigest()
    version = file_version(before, sha256)
    if size != before.st_size or file_version(after, sha256) != version:
        raise ValueError("artifact source changed while reading")
    return FileSnapshot(
        path=relative_path,
        version=version,
        sha256=sha256,
        size_bytes=size,
        content=bytes(content) if content is not None else None,
    )


def snapshot_file(
    workspace_root: Path, path: str, *, max_content_bytes: int = _CONTENT_LIMIT
) -> FileSnapshot:
    root = workspace_root_path(workspace_root)
    source = resolve_workspace_path(root, path)
    return _read_snapshot(
        source, source.relative_to(root).as_posix(), max_content_bytes=max_content_bytes
    )


class ArtifactService:
    """创建不可变 Artifact（file 复制进 managed 目录 / url 只存 metadata）。"""

    def __init__(
        self,
        store: SQLiteArtifactStore,
        workspace_root: str | Path | None = None,
        *,
        managed_dir: str | Path | None = None,
    ) -> None:
        self.store = store
        self.workspace_root = workspace_root_path(workspace_root)
        if managed_dir is None:
            managed_dir = self.workspace_root.parent / "artifacts"
        self.managed_dir = Path(managed_dir).expanduser().resolve()
        self.export_lock = asyncio.Lock()
        self._broadcaster: Broadcaster | None = None
        self.dependencies: TaskDependencies | None = None

    def set_broadcaster(self, broadcaster: Broadcaster) -> None:
        """注入通知广播器（Server 在 application.start() 后注入 hub.broadcast）。"""

        self._broadcaster = broadcaster

    # ------------------------------------------------------------------
    # publish
    # ------------------------------------------------------------------

    async def publish_file(
        self,
        *,
        path: str,
        title: str = "",
        description: str | None = None,
        run_id: str | None = None,
        conversation_id: str | None = None,
        task_id: str | None = None,
        operation_id: str | None = None,
        expected_version: str | None = None,
        validate_copy: Callable[[FileSnapshot], Awaitable[None]] | None = None,
    ) -> Artifact:
        """把 workspace 内的文件复制成不可变 Artifact。

        - 只允许 workspace-relative path（拒绝 absolute / ../ / symlink 逃逸）；
        - 复制进 managed 目录，原文件后续修改/删除不影响 Artifact。
        """

        source = resolve_workspace_path(self.workspace_root, path)
        if not await asyncio.to_thread(source.is_file):
            raise ValueError("artifact path must reference a file in the workspace")
        size_bytes = (await asyncio.to_thread(source.stat)).st_size
        if size_bytes > MAX_ARTIFACT_BYTES:
            raise ArtifactTooLargeError(
                f"artifact exceeds size limit ({size_bytes} > {MAX_ARTIFACT_BYTES})"
            )

        filename = _safe_filename(Path(path).name)
        # Prefer the standard mapping over Windows file associations (e.g. Excel).
        mime_type = (
            mimetypes.MimeTypes().guess_type(filename)[0]
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream"
        )

        artifact_id = uuid.uuid4().hex
        artifact_dir = self.managed_dir / artifact_id
        await asyncio.to_thread(artifact_dir.mkdir, parents=True, exist_ok=False)
        final_path = artifact_dir / filename
        tmp_path = artifact_dir / f".{artifact_id}.tmp"
        stored = False

        try:
            copy = asyncio.create_task(
                asyncio.to_thread(self._copy_and_digest, source, tmp_path)
            )
            try:
                snapshot = await asyncio.shield(copy)
            except asyncio.CancelledError:
                # Join the writer before cleanup, especially on Windows.
                with suppress(Exception):
                    await copy
                raise
            if expected_version is not None and snapshot.version != expected_version:
                raise ValueError("artifact source version changed before publication")
            await asyncio.to_thread(os.replace, tmp_path, final_path)
            artifact = Artifact(
                id=artifact_id,
                kind=ArtifactKind.FILE,
                title=title or filename,
                description=description,
                filename=filename,
                mime_type=mime_type,
                size_bytes=snapshot.size_bytes,
                sha256=snapshot.sha256,
                source_path=snapshot.path,
                source_version=snapshot.version,
                operation_id=operation_id,
                run_id=run_id,
                conversation_id=conversation_id,
                task_id=task_id,
                source_url=None,
                created_at=datetime.now(UTC),
            )
            preview = _CONTENT_LIMIT if validate_copy else 0
            if self.dependencies:
                preview = max(preview, self.dependencies.preview_size(snapshot.path))
            candidate = await self.readback(artifact, max_content_bytes=preview)
            if expected_version is not None:
                current = await self.inspect_file(path, max_content_bytes=0)
                if current.path != snapshot.path or current.version != expected_version:
                    raise ValueError(
                        "artifact source version changed before publication"
                    )
            if validate_copy:
                await validate_copy(candidate)
            try:
                guard = (
                    self.dependencies.commit(
                        candidate.path, run_id, conversation_id, candidate=candidate
                    )
                    if self.dependencies else nullcontext()
                )
                async with guard:
                    await self.store.create(artifact)
                    stored = True
            except (Exception, asyncio.CancelledError):
                # A lost acknowledgement may follow COMMIT. Keep the copy if
                # the row exists or the database cannot resolve the outcome.
                stored = True
                with suppress(Exception):
                    stored = await self.store.get(artifact_id) is not None
                raise
        finally:
            await asyncio.to_thread(_cleanup_temp_file, tmp_path)
            if not stored:
                await asyncio.to_thread(_cleanup_artifact_dir, artifact_dir)

        await self._notify(artifact)
        return artifact

    async def publish_url(
        self,
        *,
        url: str,
        title: str = "",
        description: str | None = None,
        run_id: str | None = None,
        conversation_id: str | None = None,
        task_id: str | None = None,
        operation_id: str | None = None,
    ) -> Artifact:
        """保存一个 http/https URL Artifact（只存 metadata，不下载内容）。"""

        parsed = urlsplit(url.strip())
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError("artifact url must be http(s)")
        normalized_url = url.strip()

        artifact = Artifact(
            kind=ArtifactKind.URL,
            title=title or normalized_url,
            description=description,
            filename=None,
            mime_type=None,
            size_bytes=0,
            sha256=None,
            run_id=run_id,
            conversation_id=conversation_id,
            task_id=task_id,
            source_url=normalized_url,
            operation_id=operation_id,
            created_at=datetime.now(UTC),
        )
        await self.store.create(artifact)
        await self._notify(artifact)
        return artifact

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    async def inspect_file(
        self, path: str, *, max_content_bytes: int = _CONTENT_LIMIT
    ) -> FileSnapshot:
        return await asyncio.to_thread(
            snapshot_file,
            self.workspace_root,
            path,
            max_content_bytes=max_content_bytes,
        )

    async def readback(
        self, artifact: Artifact, *, max_content_bytes: int = _CONTENT_LIMIT
    ) -> FileSnapshot:
        """Re-read managed bytes and check their digest against the receipt."""

        if not artifact.source_path or not artifact.source_version:
            raise ValueError("missing or invalid artifact source evidence")
        snapshot = await asyncio.to_thread(
            self.read_managed, artifact, max_content_bytes=max_content_bytes
        )
        return replace(snapshot, version=artifact.source_version)

    def read_managed(
        self,
        artifact: Artifact,
        *,
        max_content_bytes: int = 0,
        destination: BinaryIO | None = None,
    ) -> FileSnapshot:
        """Stream verified bytes, including legacy copies without source evidence."""
        if (
            artifact.kind is not ArtifactKind.FILE
            or not _ARTIFACT_ID_RE.fullmatch(artifact.id)
            or not artifact.filename
            or artifact.filename != _safe_filename(artifact.filename)
            or (os.name == "nt" and ":" in artifact.filename)
        ):
            raise ValueError("missing or invalid artifact source evidence")
        path = self.managed_dir / artifact.id / artifact.filename
        snapshot = _read_snapshot(
            path,
            artifact.source_path or artifact.filename,
            max_content_bytes=max_content_bytes,
            destination=destination,
        )
        if (
            snapshot.size_bytes != artifact.size_bytes
            or snapshot.sha256 != artifact.sha256
        ):
            raise ArtifactDigestMismatch("managed artifact digest or size mismatch")
        return snapshot

    async def file_path(self, artifact_id: str) -> Path | None:
        """file Artifact 的内部文件路径（调用方负责再次校验在 managed_dir 内）。"""

        artifact = await self.store.get(artifact_id)
        if artifact is None or artifact.kind is not ArtifactKind.FILE:
            return None
        if not artifact.filename:
            return None
        return self.managed_dir / artifact.id / artifact.filename

    async def delete_for_conversation(
        self,
        conversation_id: str,
        *,
        run_ids: tuple[str, ...] = (),
        task_ids: tuple[str, ...] = (),
    ) -> tuple[str, ...]:
        """删除会话关联的 Artifact 元数据与托管文件。"""

        artifacts = await self.store.list_related_to_conversation(
            conversation_id,
            run_ids=run_ids,
            task_ids=task_ids,
        )
        for artifact in artifacts:
            if artifact.kind is not ArtifactKind.FILE:
                continue
            if not _ARTIFACT_ID_RE.fullmatch(artifact.id):
                raise ValueError(f"invalid managed artifact id: {artifact.id}")
            artifact_dir = self.managed_dir / artifact.id
            await asyncio.to_thread(_delete_managed_artifact_dir, artifact_dir)
        artifact_ids = tuple(artifact.id for artifact in artifacts)
        await self.store.delete_many(artifact_ids)
        return artifact_ids

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _copy_and_digest(self, source: Path, destination: Path) -> FileSnapshot:
        """单次流式复制并计算摘要，同时防止复制期间文件增长越过上限。"""

        with destination.open("xb") as dst:
            snapshot = _read_snapshot(
                source,
                source.relative_to(self.workspace_root).as_posix(),
                max_content_bytes=0,
                destination=dst,
            )
            dst.flush()
            os.fsync(dst.fileno())
        return snapshot

    async def _notify(self, artifact: Artifact) -> None:
        if self._broadcaster is not None:
            try:
                await self._broadcaster(
                    "artifact.created", {"artifact": artifact.public_dict()}
                )
            except Exception as exc:
                logger.warning("artifact.created broadcast failed: %s", exc)


def _safe_filename(filename: str) -> str:
    """生成 managed directory 内使用的安全文件名。"""

    cleaned = _UNSAFE_FILENAME_RE.sub("_", filename).strip().strip(".")
    return cleaned[:240] or "artifact"


def _cleanup_temp_file(path: Path) -> None:
    with suppress(OSError):
        path.unlink(missing_ok=True)


def _cleanup_artifact_dir(path: Path) -> None:
    """清理尚未写入 metadata 的单个 Artifact 目录。"""

    if path.is_symlink():
        with suppress(OSError):
            path.unlink()
        return
    for child in path.iterdir() if path.exists() else ():
        with suppress(OSError):
            child.unlink()
    with suppress(OSError):
        path.rmdir()


def _delete_managed_artifact_dir(path: Path) -> None:
    """严格删除一个托管 Artifact 目录；异常时让上层保留会话以便重试。"""

    if path.is_symlink():
        path.unlink()
        return
    if not path.exists():
        return
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            raise RuntimeError(f"unexpected nested artifact directory: {child}")
        child.unlink()
    path.rmdir()
