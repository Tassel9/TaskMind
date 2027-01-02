"""Save a published file in its own workspace without replacing user edits."""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.sandbox.errors import SandboxPolicyError
from app.sandbox.windows import checked_file, is_protected_output

from .models import Artifact
from .service import ArtifactService, snapshot_file


def _matches(root: Path, name: str, artifact: Artifact) -> bool:
    try:
        path = checked_file(root, name)
        if path.stat().st_size != artifact.size_bytes:
            return False
        return snapshot_file(root, name, max_content_bytes=0).sha256 == artifact.sha256
    except (ValueError, OSError, SandboxPolicyError):
        return False


def save_to_workspace(
    service: ArtifactService, artifact: Artifact, check_session: Callable[[], None]
) -> tuple[str, bool]:
    """Reuse identical bytes, otherwise commit a new root-level file atomically."""
    root = service.workspace_root
    name = artifact.filename
    if (
        not name or Path(name).name != name or ":" in name or is_protected_output(name)
    ):
        raise ValueError("invalid output name")

    def check_target() -> None:
        check_session()
        if root.resolve(strict=True) != root:
            raise ValueError("workspace moved")

    check_target()
    original = artifact.source_path
    if original and _matches(root, original, artifact):
        service.read_managed(artifact)
        return original, False

    # Never link to the managed copy. Editing the export must leave it intact.
    base = Path(name)
    check_target()
    staged = NamedTemporaryFile(dir=root, prefix=".taskmind-", delete=False)
    temp = Path(staged.name)
    identity = os.fstat(staged.fileno())
    try:
        with staged:
            service.read_managed(artifact, destination=staged)
            staged.flush()
            os.fsync(staged.fileno())
        for index in range(1000):
            candidate = name if not index else f"{base.stem} ({index}){base.suffix}"
            check_target()
            try:
                target = checked_file(root, candidate, new=True)
            except SandboxPolicyError:
                if not os.path.lexists(root / candidate):
                    raise
                if _matches(root, candidate, artifact):
                    return candidate, False
                continue
            current = temp.lstat()
            if (
                not os.path.samestat(identity, current)
                or current.st_size != artifact.size_bytes
            ):
                raise ValueError("staged file changed")
            try:
                # Windows rename and POSIX link both fail if the name is taken.
                if os.name == "nt":
                    temp.rename(target)
                else:
                    os.link(temp, target)
            except FileExistsError:
                if _matches(root, candidate, artifact):
                    return candidate, False
                continue
            return candidate, True
        raise FileExistsError("too many copies")
    finally:
        with suppress(OSError):
            if os.path.samestat(identity, temp.lstat()):
                temp.unlink()
