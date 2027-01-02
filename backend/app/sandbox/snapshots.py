"""Immutable file checkpoints held only by the current Run attempt."""

import hashlib
import io
import zipfile
from pathlib import Path, PureWindowsPath

from app.run_scope import current_run_scope, ensure_active

from .authorization import current_operation_id, digest
from .errors import SandboxPolicyError
from .windows import _MAX_BYTES, _MAX_FILES, checked_file, is_protected_output

Files = tuple[tuple[str, bytes], ...]


def require_scope():
    ensure_active()
    scope = current_run_scope.get()
    if not scope or not scope.run_id:
        raise SandboxPolicyError("file snapshots require a running task")
    return scope


def names(items) -> tuple[str, ...]:
    if not isinstance(items, list) or not 1 <= len(items) <= _MAX_FILES:
        raise SandboxPolicyError("expected 1 to 32 snapshot files")
    seen = set()
    for item in items:
        if not isinstance(item, str) or not item or is_protected_output(item):
            raise SandboxPolicyError("invalid snapshot path")
        path = PureWindowsPath(item)
        key = path.as_posix().casefold()
        if (
            path.anchor
            or not path.parts
            or ".." in path.parts
            or ":" in item
            or key in seen
            or path.as_posix() != item
            or "\0" in item
        ):
            raise SandboxPolicyError("unsafe or duplicate snapshot path")
        seen.add(key)
    return tuple(sorted(items))


def manifest(files: Files):
    return [
        {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in files
    ]


def _key(workspace: Path, files: Files):
    return digest([str(workspace), manifest(files)])


def load(workspace: Path, key: str) -> Files:
    files = require_scope().sandbox_files.get(key)
    if files is None or _key(workspace, files) != key:
        raise SandboxPolicyError("snapshot unavailable for this task and workspace")
    return files


def restore(workspace: Path, work: Path, key: str, count: int, size: int):
    files = load(workspace, key)
    if (
        count + len(files) > _MAX_FILES
        or size + sum(len(d) for _, d in files) > _MAX_BYTES
    ):
        raise SandboxPolicyError("combined sandbox input limit exceeded")
    for name, data in files:
        target = work / name
        target.parent.mkdir(parents=True, exist_ok=True)
        # Existing workspace inputs always win. Never silently overwrite one.
        checked_file(work, name, new=True)
        with target.open("xb") as dest:
            dest.write(data)


def read_completed(work: Path, requested: tuple[str, ...]) -> Files:
    from ._win_sessions import require_completed

    require_completed(work, current_operation_id())
    remaining = _MAX_BYTES
    result = []
    for name in names(list(requested)):
        source = checked_file(work, name)
        with source.open("rb") as handle:
            data = handle.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise SandboxPolicyError("snapshot exceeds transfer limit")
        result.append((name, data))
    return tuple(result)


def save(workspace: Path, files: Files) -> dict:
    snapshots = require_scope().sandbox_files
    key = _key(workspace, files)
    if key not in snapshots:
        used = sum(len(d) for group in snapshots.values() for _, d in group)
        if (
            len(snapshots) >= 16
            or used + sum(len(d) for _, d in files) > 4 * _MAX_BYTES
        ):
            raise SandboxPolicyError("run snapshot budget exhausted")
        snapshots[key] = files
    return {"id": key, "files": manifest(files)}


def archive(files: Files) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in files:
            bundle.writestr(zipfile.ZipInfo(name), data)
    return buffer.getvalue()
