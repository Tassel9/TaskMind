"""Stage only named inputs. A child never receives a handle to the workspace."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Any

from .backends import SandboxBackend
from .errors import SandboxPolicyError
from .models import SandboxLaunchSpec, SandboxNetworkMode, SandboxPolicy

BACKEND = "windows_appcontainer"
_MAX_BYTES = 8 * 1024 * 1024
_MAX_FILES = 32
_BLOCKED = frozenset({".env", ".git", ".taskmind", ".ssh", ".aws", ".venv"})


def _reserved(name: str) -> bool:
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(name)
    return PureWindowsPath(name).is_reserved()


def checked_file(root: Path, name: str, *, new: bool = False) -> Path:
    path = PureWindowsPath(name)
    if (
        not name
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
) -> dict[str, str]:
    """After job shutdown, import one approved new file without replacement."""
    from app.artifact.service import file_version

    source = checked_file(work, name)
    if source.stat().st_size > _MAX_BYTES:
        raise SandboxPolicyError("output exceeds sandbox transfer limit")
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if metadata.get("expected_sha256", digest) != digest:
        raise SandboxPolicyError("output does not match the requested bytes")
    target = checked_file(root, name, new=True)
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
        # Check again after the transaction and never replace a competing file.
        checked_file(root, name, new=True)
        if file_version(tmp.stat(), digest) != version:
            raise SandboxPolicyError("staged file changed")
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
    if launch.backend != BACKEND:
        yield launch
        return
    from ._win_launch import profile

    if len(inputs) > _MAX_FILES or (inputs and launch.args[3] == "none"):
        raise SandboxPolicyError("unsupported number of sandbox inputs")
    with tempfile.TemporaryDirectory(prefix="taskmind-sandbox-") as tmp:
        home = Path(tmp)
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
        args = list(launch.args)
        binary = Path(args[5])
        system32 = Path(os.environ["SystemRoot"]) / "System32"
        if binary.resolve().parent != system32.resolve():
            # Support self-contained native stdio servers. Never grant execute
            # permission on an entire host package or user directory.
            (home / "bin").mkdir()
            staged = home / "bin" / "server.exe"
            shutil.copyfile(binary, staged)
            args[5] = str(staged)
        with profile(home, writable=args[3] == "workspace_write") as identity:
            args[3] = identity
            yield launch.model_copy(update={"cwd": tmp, "args": tuple(args)})
