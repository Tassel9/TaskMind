"""Bind startup trust to the local program, resolved configuration and workspace."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp.client.stdio import get_default_environment

from app.sandbox import SandboxFilesystemMode, SandboxPolicyError, SandboxSupervisor
from app.sandbox.authorization import ExecutionInfo, describe_execution, file_sha256
from app.sandbox.preflight import prepare_mcp_launch

from .models import MCPServerConfig

_SCRIPT_SUFFIXES = {
    ".py",
    ".pyw",
    ".pyz",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".mts",
    ".cts",
    ".ps1",
    ".cmd",
    ".bat",
    ".sh",
    ".rb",
    ".pl",
    ".php",
    ".jar",
    ".dll",
}


def _host_scripts(cwd: Path, args: tuple[str, ...]) -> dict[str, str]:
    """Bind explicit script paths, without running interpreters or resolving imports."""
    scripts = {}
    for arg in args:
        value = arg.partition("=")[2] if arg.startswith("--") else arg
        if Path(value).suffix.casefold() not in _SCRIPT_SUFFIXES:
            continue
        if value.replace("/", "\\").startswith("\\\\"):
            raise SandboxPolicyError("无法核验远程共享上的宿主脚本")
        path = cwd / value
        try:
            if path.is_file():
                scripts[str(path.resolve(strict=True))] = file_sha256(path)
        except (OSError, ValueError, RuntimeError):
            # An argument can contain credentials. Never include it in RPC errors.
            raise SandboxPolicyError("无法读取宿主脚本以核验版本") from None
    return scripts


def execution_for(
    config: MCPServerConfig,
    supervisor: SandboxSupervisor,
    arguments: dict[str, Any],
    *,
    tool: str | None = None,
) -> ExecutionInfo:
    spec = prepare_mcp_launch(config, supervisor)
    configuration = {"server": config.model_dump(mode="json"), "tool": tool}
    if spec.backend == "host":
        # Match stdio_client's effective environment, including SDK defaults.
        # describe_execution exposes only a digest of this configuration.
        configuration["environment"] = {**get_default_environment(), **spec.env}
        configuration["scripts"] = _host_scripts(Path(spec.cwd), spec.args)
    return describe_execution(
        spec,
        supervisor.workspace_root,
        config.sandbox,
        arguments,
        configuration=configuration,
    )


def host_execution(
    config: MCPServerConfig, supervisor: SandboxSupervisor
) -> ExecutionInfo:
    if config.sandbox.filesystem is not SandboxFilesystemMode.HOST:
        raise SandboxPolicyError("仅宿主模式需要确认程序启动")
    return execution_for(config, supervisor, {})
