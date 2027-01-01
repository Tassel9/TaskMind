"""Host-computed authorization for one process dispatch and its snapshot."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .errors import SandboxPolicyError
from .models import SandboxConfig, SandboxLaunchSpec
from .windows import _MAX_BYTES, _MAX_FILES, BACKEND, checked_file

POLICY_VERSION = "execution-v1"


class InputVersion(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    size: int
    sha256: str


class ExecutionInfo(BaseModel):
    """Safe to persist. Never include raw argv, environment values or file data."""

    model_config = ConfigDict(frozen=True)

    policy_version: str
    workspace: str
    working_directory: str
    program: str
    program_sha256: str
    backend: str
    sandboxed: bool
    filesystem: str
    network: str
    input_files: tuple[InputVersion, ...]
    output_file: str | None
    launch_sha256: str
    arguments_sha256: str
    configuration_sha256: str
    script_runtime: str = Field(default="", exclude_if=lambda v: not v)
    snapshot_inputs: tuple[InputVersion, ...] = Field(
        default=(), exclude_if=lambda v: not v
    )

    @property
    def signature(self) -> str:
        return digest(self.model_dump(mode="json"))


def digest(value: Any) -> str:
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def file_sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _input_versions(root: Path, names: tuple[str, ...]) -> tuple[InputVersion, ...]:
    if len(names) > _MAX_FILES:
        raise SandboxPolicyError("unsupported number of sandbox inputs")
    versions = []
    seen = set()
    remaining = _MAX_BYTES
    for name in names:
        path = checked_file(root, name)
        relative = path.relative_to(root).as_posix()
        if relative.casefold() in seen:
            raise SandboxPolicyError("duplicate sandbox input")
        seen.add(relative.casefold())
        with path.open("rb") as file:
            if not os.path.samestat(os.fstat(file.fileno()), path.lstat()):
                raise SandboxPolicyError("input changed during authorization")
            data = file.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise SandboxPolicyError("sandbox input limit exceeded")
        versions.append(
            InputVersion(
                path=relative, size=len(data), sha256=hashlib.sha256(data).hexdigest()
            )
        )
    return tuple(versions)


def describe_execution(
    spec: SandboxLaunchSpec,
    workspace: Path,
    sandbox: SandboxConfig,
    arguments: dict[str, Any],
    *,
    configuration: dict[str, Any],
    output_file: str | None = None,
) -> ExecutionInfo:
    # Windows starts a trusted launcher. Display and hash the program it
    # actually stages, while also binding the entire compiled launch spec.
    program = Path(spec.args[5] if spec.backend == BACKEND else spec.command)
    directory = workspace / spec.args[4] if spec.backend == BACKEND else Path(spec.cwd)
    restored = ()
    if spec.snapshot_id:
        from .snapshots import load, manifest

        restored = tuple(
            InputVersion(**entry)
            for entry in manifest(load(workspace, spec.snapshot_id))
        )
    return ExecutionInfo(
        policy_version=POLICY_VERSION,
        script_runtime=spec.script_runtime,
        snapshot_inputs=restored,
        workspace=str(workspace),
        working_directory=str(directory),
        program=str(program),
        program_sha256=file_sha256(program),
        backend=spec.backend,
        sandboxed=spec.sandboxed,
        filesystem=sandbox.filesystem.value if spec.sandboxed else "host",
        network=sandbox.network.value if spec.sandboxed else "unrestricted",
        input_files=_input_versions(workspace, sandbox.input_files),
        output_file=output_file,
        launch_sha256=digest(spec.model_dump(mode="json")),
        arguments_sha256=digest(arguments),
        configuration_sha256=digest([sandbox.model_dump(mode="json"), configuration]),
    )


# Isolated MCP creates a child asyncio task. ContextVar propagation keeps its
# authorization private to this call even when several tools run concurrently.
_dispatch: ContextVar[tuple[ExecutionInfo | None, str | None]] = ContextVar(
    "sandbox_dispatch", default=(None, None)
)


@contextmanager
def dispatch_scope(
    execution: ExecutionInfo | None, operation_id: str | None
) -> Iterator[None]:
    token = _dispatch.set((execution, operation_id))
    try:
        yield
    finally:
        _dispatch.reset(token)


def current_operation_id() -> str | None:
    return _dispatch.get()[1]


def verify_launch(spec: SandboxLaunchSpec) -> None:
    expected, _ = _dispatch.get()
    if expected is None:  # Discovery has its own startup policy.
        return
    if digest(spec.model_dump(mode="json")) != expected.launch_sha256:
        raise SandboxPolicyError("launch configuration changed after approval")
    if spec.backend != BACKEND and file_sha256(Path(spec.command)) != (
        expected.program_sha256
    ):
        raise SandboxPolicyError("program changed after approval")


def verify_snapshot(program: Path, work: Path, inputs: tuple[str, ...]) -> None:
    expected, _ = _dispatch.get()
    if expected is None:
        return
    if file_sha256(program) != expected.program_sha256:
        raise SandboxPolicyError("staged program changed after approval")
    if _input_versions(work, inputs) != expected.input_files:
        raise SandboxPolicyError("staged inputs changed after approval")
