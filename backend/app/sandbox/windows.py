"""Stage only named inputs. A child never receives a handle to the workspace."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Any

from app.run_scope import ensure_active

from .backends import SandboxBackend
from .errors import SandboxPolicyError
from .models import SandboxLaunchSpec, SandboxNetworkMode, SandboxPolicy

BACKEND = "windows_appcontainer"
_MAX_BYTES = 8 * 1024 * 1024
_MAX_FILES = 32
_BLOCKED = frozenset({".env", ".git", ".taskmind", ".ssh", ".aws", ".venv"})
_AUTOMATIC_CONFIG = {
    ".claude",
    ".claude.json",
    ".codex",
    ".cursor",
    ".cursorrules",
    ".devcontainer",
    ".devcontainer.json",
    ".editorconfig",
    ".envrc",
    ".gitconfig",
    ".gitattributes",
    ".github",
    ".gitmodules",
    ".idea",
    ".mcp.json",
    ".vscode",
    ".vs",
    ".windsurf",
    ".windsurfrules",
    "agents.md",
    "agents.override.md",
    "claude.md",
    "gemini.md",
    "mcp.json",
    "sitecustomize.py",
    "usercustomize.py",
}


def is_protected_output(name: str) -> bool:
    """Reject auto-loaded workspace configuration in ordinary write tools."""
    for part in PureWindowsPath(name).parts:
        part = part.partition(":")[0].rstrip(". ").casefold()
        if (
            part in _BLOCKED
            or part in _AUTOMATIC_CONFIG
            or part.startswith(".env.")
            or part.endswith(".code-workspace")
        ):
            return True
    return False


def recover_orphaned_sessions() -> dict[str, int]:
    """Reap abandoned local Windows sessions without replaying any operation."""
    if os.name != "nt":
        return {"recovered": 0, "active": 0, "unverified": 0}
    from ._win_sessions import recover

    return recover()


async def stop_launcher(
    launch: SandboxLaunchSpec, process: asyncio.subprocess.Process
) -> None:
    """Give the launcher time to drain its job before the hard-kill fallback."""
    if launch.backend != BACKEND or process.returncode is not None:
        return
    from ._win_launch import cancellation_event

    home = Path(launch.cwd)
    try:
        with cancellation_event(home, signal=True):
            async with asyncio.timeout(2.5):
                # Process.wait() may need a pipe reader the caller cancelled.
                while process.returncode is None:
                    await asyncio.sleep(0.01)
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "Sandbox %s graceful stop failed: %s", home.name, type(exc).__name__
        )


def _reserved(name: str) -> bool:
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(name)
    return PureWindowsPath(name).is_reserved()


def checked_file(root: Path, name: str, *, new: bool = False) -> Path:
    path = PureWindowsPath(name)
    if (
        not name
        or (new and is_protected_output(name))
        or path.anchor
        or not path.parts
        or len(path.parts) > 32
        or any(
            p == ".."
            or p.lower() in _BLOCKED
            or p.lower().startswith(".env.")
            or ":" in p
            or p.endswith((" ", "."))
            or _reserved(p)
            for p in path.parts
        )
    ):
        raise SandboxPolicyError("invalid or protected sandbox path")
    current = root
    for part in path.parts:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if new and current == root.joinpath(*path.parts):
                # Resolve existing parents, including DOS short-name aliases.
                try:
                    canonical = current.resolve().relative_to(root.resolve())
                except ValueError as exc:
                    raise SandboxPolicyError("output outside workspace") from exc
                if is_protected_output(canonical.as_posix()):
                    raise SandboxPolicyError("protected sandbox output path")
                return current
            raise SandboxPolicyError("missing sandbox file or directory") from None
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
            raise SandboxPolicyError("links and reparse points are not allowed")
    if new or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SandboxPolicyError("expected a single regular file, no overwrite")
    return current


async def collect_output(
    work: Path,
    root: Path,
    name: str,
    metadata: dict[str, Any],
    *,
    bundle_files: tuple[str, ...] = (),
) -> dict[str, str]:
    """After job shutdown, import one approved new file without replacement."""
    from app.artifact.service import file_version

    from ._win_sessions import require_completed
    from .authorization import current_operation_id

    operation_id = current_operation_id()
    if metadata.get("operation_id", operation_id) != operation_id:
        raise SandboxPolicyError("sandbox operation changed before import")
    target = checked_file(root, name, new=True)
    require_completed(work, operation_id)
    if bundle_files:
        from .snapshots import archive, read_completed

        if target.suffix.lower() != ".zip":
            raise SandboxPolicyError("a file bundle requires a new ZIP target")
        data = archive(read_completed(work, bundle_files))
    else:
        source = checked_file(work, name)
        with source.open("rb") as handle:
            data = handle.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise SandboxPolicyError("output exceeds sandbox transfer limit")
    digest = hashlib.sha256(data).hexdigest()
    if metadata.get("expected_sha256", digest) != digest:
        raise SandboxPolicyError("output does not match the requested bytes")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".taskmind-") as folder:
        tmp = Path(folder) / "verified"
        tmp.write_bytes(data)
        if hashlib.sha256(tmp.read_bytes()).hexdigest() != digest:
            raise SandboxPolicyError("output verification failed")
        relative = target.relative_to(root).as_posix()
        version = file_version(tmp.stat(), digest)
        store = metadata.get("operation_store")
        if store:
            await store.stage_import(
                metadata["operation_id"], str(root), relative, digest, version
            )
        # Deliver a pending cancellation before the final synchronous commit.
        await asyncio.sleep(0)
        checked_file(root, name, new=True)
        if file_version(tmp.stat(), digest) != version:
            raise SandboxPolicyError("staged file changed")
        ensure_active()
        os.link(tmp, target)
    metadata.update(
        workspace=str(root),
        relative_path=relative,
        target_digest=digest,
        target_version=version,
    )
    return {"path": relative, "sha256": digest, "version": version}


class WindowsSandboxBackend(SandboxBackend):
    def __init__(self, root: Path) -> None:
        self.root = root

    def prepare(
        self,
        *,
        command: Path,
        args: tuple[str, ...],
        env: dict[str, str],
        policy: SandboxPolicy,
    ) -> SandboxLaunchSpec:
        if policy.network is not SandboxNetworkMode.DENIED or policy.allowed_domains:
            raise SandboxPolicyError("Windows sandbox only supports denied networking")
        if command.suffix.lower() != ".exe":
            raise SandboxPolicyError("a native executable is required")
        if not policy.working_directory.is_relative_to(self.root):
            raise SandboxPolicyError("sandbox cwd outside workspace")
        directory = policy.working_directory.relative_to(self.root)
        if any(p.lower() in _BLOCKED for p in directory.parts):
            raise SandboxPolicyError("protected cwd")
        # A prepared specification is inert until activate() creates the profile.
        return SandboxLaunchSpec(
            command=getattr(sys, "_base_executable", sys.executable),
            args=(
                "-I",
                "-S",
                str(Path(__file__).with_name("_win_launch.py")),
                policy.filesystem.value,
                str(directory),
                str(command),
                *args,
            ),
            cwd=str(self.root),
            env={"SystemRoot": os.environ["SystemRoot"]},
            backend=BACKEND,
            sandboxed=True,
        )


@contextmanager
def activate(
    launch: SandboxLaunchSpec, workspace: Path, inputs: tuple[str, ...] = ()
) -> Iterator[SandboxLaunchSpec]:
    from .authorization import current_operation_id, verify_launch, verify_snapshot

    verify_launch(launch)
    if launch.backend != BACKEND:
        yield launch
        return
    from ._win_sessions import provision, session

    if len(inputs) > _MAX_FILES or (inputs and launch.args[3] == "none"):
        raise SandboxPolicyError("unsupported number of sandbox inputs")
    with session(current_operation_id()) as home:
        work = home / "work"
        (work / launch.args[4]).mkdir(parents=True)
        (home / "tmp").mkdir()
        size = 0
        for item in inputs:
            source = checked_file(workspace, item)
            dest = work / source.relative_to(workspace)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as file:
                if not os.path.samestat(os.fstat(file.fileno()), source.lstat()):
                    raise SandboxPolicyError("input changed during snapshot")
                data = file.read(_MAX_BYTES - size + 1)
            size += len(data)
            if size > _MAX_BYTES:
                raise SandboxPolicyError("sandbox input limit exceeded")
            dest.write_bytes(data)
        if launch.snapshot_id:
            from .snapshots import restore

            restore(workspace, work, launch.snapshot_id, len(inputs), size)
        args = list(launch.args)
        binary = Path(args[5])
        system32 = Path(os.environ["SystemRoot"]) / "System32"
        if binary.resolve().parent != system32.resolve():
            # Support self-contained native stdio servers. Never grant execute
            # permission on an entire host package or user directory.
            (home / "bin").mkdir()
            filename = {"": "server.exe", "python": "python.exe", "node": "node.exe"}
            staged = home / "bin" / filename[launch.script_runtime]
            shutil.copyfile(binary, staged)
            args[5] = str(staged)
        if launch.python_image:
            from .runtimes import stage_runtime

            stage_runtime(home / "bin", launch.python_image)
        verify_snapshot(Path(args[5]), work, inputs)
        args[3] = provision(home, writable=args[3] == "workspace_write")
        yield launch.model_copy(update={"cwd": str(home), "args": tuple(args)})
