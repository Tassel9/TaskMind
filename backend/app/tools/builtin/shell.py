"""Shell 命令执行工具（需人工审核）。

危险操作，权限档位为 HUMAN_APPROVAL：模型可以申请调用，
但执行前必须经过 ApprovalGate 的人工确认。
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any

from app.models.types import ToolDefinition, ToolPermission
from app.sandbox import (
    SandboxConfig,
    SandboxLaunchSpec,
    SandboxNetworkMode,
    SandboxPolicyError,
    SandboxSupervisor,
    SandboxUnavailableError,
    runtimes,
    snapshots,
)
from app.sandbox.authorization import ExecutionInfo, describe_execution, verify_launch
from app.sandbox.capacity import capacity
from app.sandbox.windows import (
    BACKEND,
    activate,
    checked_file,
    collect_output,
    stop_launcher,
)

from ..base import BaseTool
from ..hooks import ToolExecutionContext
from ._workspace import resolve_workspace_path, workspace_root_path

if TYPE_CHECKING:
    from app.task.dependencies import TaskDependencies

MAX_SHELL_TIMEOUT_SECONDS = 120.0
_ISOLATED_OPTIONS = {
    "runtime": {
        "type": "string", "enum": ["cmd", "python", "node"],
        "description": (
            "Explicit offline Windows sandbox. command is cmd built-ins (default), "
            "inline Python (limited standard library) or JavaScript (installed Node)."
        ),
    },
    "access": {
        "type": "string", "enum": ["read_only", "workspace_write"],
        "description": "Named input copies only. read_only forbids publishing.",
    },
    "save_files": {
        "type": "array", "items": {"type": "string"},
        "description": (
            "Checkpoint these paths for this run only, without output_file. "
            "Use forward slashes. Returns snapshot.id."
        ),
    },
    "resume_snapshot": {
        "type": "string",
        "description": "Restore a fresh copy by snapshot.id in the same running task.",
    },
    "bundle_files": {
        "type": "array", "items": {"type": "string"},
        "description": (
            "Publish named outputs together in one new output_file ending in .zip. "
            "Use forward slashes. Total up to 8 MiB including ZIP headers."
        ),
    },
}


@dataclass(frozen=True)
class _ShellLaunch:
    spec: SandboxLaunchSpec
    config: SandboxConfig
    cwd: Path
    timeout: float
    output: str | None
    save: tuple[str, ...] = ()
    bundle: tuple[str, ...] = ()


class ShellCommandTool(BaseTool):
    def __init__(
        self,
        workspace_root: str | Path | None = None,
        *,
        sandbox_supervisor: SandboxSupervisor | None = None,
    ) -> None:
        self._workspace_root = workspace_root_path(workspace_root)
        self._sandbox_supervisor = sandbox_supervisor
        self.dependencies: TaskDependencies | None = None

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="run_shell_command",
            description=(
                "Run a command in a private sandbox. On Windows use cmd built-ins. "
                "Only named inputs are copied in. To keep a new file, declare "
                "output_file. Other changes are discarded. Requires approval."
            ),
            parameters={
                "type": "object",
                "properties": {
                    **_ISOLATED_OPTIONS,
                    "command": {
                        "type": "string",
                        "description": "The shell command to execute.",
                    },
                    "input_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Input paths, 8 MiB total.",
                    },
                    "output_file": {
                        "type": "string",
                        "description": "A new workspace path to import on success.",
                    },
                    "working_directory": {
                        "type": "string",
                        "description": (
                            "Optional subdirectory (relative to the workspace) "
                            "in which to run the command. Defaults to the "
                            "workspace root."
                        ),
                    },
                    "timeout_seconds": {
                        "type": "number",
                        "description": (
                            "Maximum seconds to wait before terminating. "
                            f"Capped at {MAX_SHELL_TIMEOUT_SECONDS:g}."
                        ),
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            strict=False,
            permission=ToolPermission.HUMAN_APPROVAL,
        )

    @property
    def workspace_root(self) -> Path:
        return self._workspace_root

    async def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._run(arguments, {})

    async def execute_with_context(
        self, arguments: dict[str, Any], context: ToolExecutionContext
    ) -> dict[str, Any]:
        return await self._run(arguments, context.metadata, context=context)

    def execution_info(self, arguments: dict[str, Any]) -> ExecutionInfo:
        launch = self._prepare(arguments)
        return describe_execution(
            launch.spec,
            self._workspace_root,
            launch.config,
            arguments,
            configuration={
                "timeout": launch.timeout,
                "permission": self.definition.permission,
            },
            output_file=launch.output,
        )

    def _prepare(self, arguments: dict[str, Any]) -> _ShellLaunch:
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("'command' must be a non-empty string")

        cwd = self._workspace_root
        raw_directory = arguments.get("working_directory")
        if raw_directory is not None:
            if not isinstance(raw_directory, str):
                raise ValueError("'working_directory' must be a string")
            cwd = resolve_workspace_path(
                self._workspace_root,
                raw_directory,
                allow_root=True,
            )

        timeout = arguments.get("timeout_seconds", 30.0)
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("'timeout_seconds' must be a positive number")
        timeout = min(float(timeout), MAX_SHELL_TIMEOUT_SECONDS)

        if self._sandbox_supervisor is None:
            raise SandboxUnavailableError("Shell requires a sandbox supervisor")
        inputs = arguments.get("input_files", [])
        output = arguments.get("output_file")
        if not isinstance(inputs, list) or not all(isinstance(i, str) for i in inputs):
            raise ValueError("input_files must be a list of workspace paths")
        if output is not None:
            if not isinstance(output, str) or not output:
                raise ValueError("output_file must be a relative path")
            target = checked_file(self._workspace_root, output, new=True)
            output = target.relative_to(self._workspace_root).as_posix()
        if _ISOLATED_OPTIONS.keys() & arguments.keys():
            return self._isolated(arguments, command, inputs, output, cwd, timeout)
        executable = (
            str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
            if os.name == "nt"
            else "/bin/sh"
        )
        config = SandboxConfig(
            network=SandboxNetworkMode.DENIED, input_files=tuple(inputs)
        )
        spec = self._sandbox_supervisor.prepare_launch(
            command=executable,
            args=("-c", command),
            env=_shell_environment(),
            cwd=str(cwd),
            config=config,
        )
        if (output or inputs) and spec.backend != BACKEND:
            raise SandboxPolicyError("staged file transfer is unavailable")
        return _ShellLaunch(spec, config, cwd, timeout, output)

    def _isolated(self, arguments, code, inputs, output, cwd, timeout):
        runtime = arguments.get("runtime", "cmd")
        access = arguments.get("access", "workspace_write")
        if access not in ("read_only", "workspace_write"):
            raise SandboxPolicyError("invalid sandbox access")
        save = (
            snapshots.names(arguments["save_files"])
            if "save_files" in arguments else ()
        )
        bundle = (
            snapshots.names(arguments["bundle_files"])
            if "bundle_files" in arguments else ()
        )
        if save and output or access == "read_only" and (output or save):
            raise SandboxPolicyError("conflicting save, import or read-only request")
        if bundle and (not output or not output.lower().endswith(".zip")):
            raise SandboxPolicyError("bundle requires a new ZIP output_file")
        key = arguments.get("resume_snapshot", "")
        if "resume_snapshot" in arguments:
            if not isinstance(key, str) or not key:
                raise SandboxPolicyError("expected a snapshot ID")
            snapshots.load(self._workspace_root, key)
        if save:
            snapshots.require_scope()
        if os.name != "nt":
            raise SandboxUnavailableError("Windows isolation required")
        if runtime == "cmd":
            executable = str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
            args = ("-c", code)
        else:
            executable, args = runtimes.interpreter(runtime, code, self._workspace_root)
        config = SandboxConfig(
            filesystem=access, network=SandboxNetworkMode.DENIED, input_files=inputs
        )
        spec = self._sandbox_supervisor.prepare_launch(
            command=executable, args=args, env=_shell_environment(),
            cwd=str(cwd), config=config,
        )
        if spec.backend != BACKEND or not spec.sandboxed:
            raise SandboxPolicyError("isolated runtime unavailable")
        spec = spec.model_copy(update={
            "script_runtime": runtime if runtime in ("python", "node") else "",
            "python_image": runtimes.python_version() if runtime == "python" else "",
            "snapshot_id": key,
        })
        return _ShellLaunch(spec, config, cwd, timeout, output, save, bundle)

    async def _run(
        self, arguments: dict[str, Any], metadata: dict[str, Any],
        *, context: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        prepared = self._prepare(arguments)
        spec = prepared.spec
        output = prepared.output
        if output and "expected_path" in metadata:
            if self._workspace_root / output != metadata["expected_path"]:
                raise SandboxPolicyError("output outside frozen delivery goal")
        verify_launch(spec)
        started_at = perf_counter()
        async with capacity.slot(spec.backend):
            return await self._execute_prepared(
                prepared, arguments, metadata, context, started_at
            )

    async def _execute_prepared(
        self, prepared: _ShellLaunch, arguments: dict[str, Any],
        metadata: dict[str, Any], context: ToolExecutionContext | None,
        started_at: float,
    ) -> dict[str, Any]:
        spec = prepared.spec
        output = prepared.output
        timed_out = False
        transferred = None
        snapshot = None
        with activate(
            spec, self._workspace_root, prepared.config.input_files
        ) as launch:
            process = await asyncio.create_subprocess_exec(
                launch.command,
                *launch.args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=launch.cwd,
                env=launch.env,
                **(
                    {"creationflags": subprocess.CREATE_NO_WINDOW}
                    if os.name == "nt"
                    else {"start_new_session": True}
                ),
            )
            assert process.stdout is not None and process.stderr is not None
            stdout, stderr = bytearray(), bytearray()
            readers = [
                asyncio.create_task(_capture(process.stdout, stdout)),
                asyncio.create_task(_capture(process.stderr, stderr)),
            ]
            try:
                async with asyncio.timeout(prepared.timeout):
                    await asyncio.gather(*readers)
                    await process.wait()
            except TimeoutError:
                timed_out = True
            finally:
                for reader in readers:
                    if not reader.done():
                        reader.cancel()
                try:
                    await stop_launcher(launch, process)
                finally:
                    # A second cancellation must still close the only Job handle.
                    if process.returncode is None:
                        _terminate_process(process)
                    await asyncio.gather(*readers, return_exceptions=True)
                    await process.communicate()
            if prepared.save and not timed_out and process.returncode == 0:
                files = snapshots.read_completed(
                    Path(launch.cwd) / "work", prepared.save
                )
                snapshot = snapshots.save(self._workspace_root, files)
            if output and not timed_out and process.returncode == 0:
                guard = (
                    self.dependencies.commit(
                        output, context.run_id if context else None,
                        context.conversation_id if context else None,
                    ) if self.dependencies else nullcontext()
                )
                async with guard:
                    transferred = await collect_output(
                        Path(launch.cwd) / "work",
                        self._workspace_root,
                        output,
                        metadata,
                        bundle_files=prepared.bundle,
                    )

        encoding = "mbcs" if os.name == "nt" else "utf-8"
        if arguments.get("runtime") in ("python", "node"):
            encoding = "utf-8"
        return {
            "command": arguments["command"],
            "working_directory": str(prepared.cwd),
            "exit_code": process.returncode,
            "timed_out": timed_out,
            "stdout": stdout.decode(encoding, errors="replace"),
            "stderr": stderr.decode(encoding, errors="replace"),
            "duration_ms": round((perf_counter() - started_at) * 1000, 3),
            "backend": spec.backend,
            "sandboxed": spec.sandboxed,
            "output_file": transferred,
            **({"snapshot": snapshot} if snapshot else {}),
        }


async def _capture(stream: asyncio.StreamReader, target: bytearray) -> None:
    while chunk := await stream.read(16384):
        if len(target) + len(chunk) > 1024 * 1024:
            raise SandboxPolicyError("shell output exceeded 1 MiB")
        target.extend(chunk)


def _terminate_process(process: asyncio.subprocess.Process) -> None:
    """终止整个进程组，避免遗留子进程。"""
    try:
        if hasattr(os, "killpg"):
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        else:  # pragma: no cover - Windows
            process.kill()
    except (ProcessLookupError, PermissionError):
        pass


def _shell_environment() -> dict[str, str]:
    """Shell 只继承执行所需环境，不向命令暴露 Provider 密钥。"""

    safe_keys = ("HOME", "LANG", "LC_ALL", "PATH", "TMPDIR")
    return {key: os.environ[key] for key in safe_keys if os.environ.get(key)}
