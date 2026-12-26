"""Bind startup trust to the local program, resolved configuration and workspace."""

from __future__ import annotations

from typing import Any

from app.sandbox import SandboxFilesystemMode, SandboxPolicyError, SandboxSupervisor
from app.sandbox.authorization import ExecutionInfo, describe_execution
from app.sandbox.preflight import prepare_mcp_launch

from .models import MCPServerConfig


def execution_for(
    config: MCPServerConfig,
    supervisor: SandboxSupervisor,
    arguments: dict[str, Any],
    *,
    tool: str | None = None,
) -> ExecutionInfo:
    spec = prepare_mcp_launch(config, supervisor)
    return describe_execution(
        spec,
        supervisor.workspace_root,
        config.sandbox,
        arguments,
        configuration={"server": config.model_dump(mode="json"), "tool": tool},
    )


def host_execution(
    config: MCPServerConfig, supervisor: SandboxSupervisor
) -> ExecutionInfo:
    if config.sandbox.filesystem is not SandboxFilesystemMode.HOST:
        raise SandboxPolicyError("仅宿主模式需要确认程序启动")
    return execution_for(config, supervisor, {})
