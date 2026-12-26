"""MCP 配置与运行状态模型。"""

from __future__ import annotations

import re
import sys
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.types import ToolPermission
from app.sandbox import SandboxConfig

_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9_]+$")


class MCPTransport(StrEnum):
    """TaskMind 当前支持的 MCP 传输类型。"""

    STDIO = "stdio"


class MCPServerState(StrEnum):
    """MCP Server 的当前连接状态。"""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    FAILED = "failed"


class MCPServerConfig(BaseModel):
    """一个 stdio MCP Server 的静态配置。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    transport: MCPTransport = MCPTransport.STDIO
    command: str = Field(min_length=1)
    args: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    enabled: bool = True
    startup_timeout_seconds: float = Field(default=15.0, gt=0)
    call_timeout_seconds: float = Field(default=30.0, gt=0)
    permission: ToolPermission = ToolPermission.HUMAN_APPROVAL
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)

    @classmethod
    def for_installation(cls, params: dict[str, Any]) -> MCPServerConfig:
        """Only newly installed Windows servers inherit offline defaults."""
        sandbox = params.get("sandbox", {})
        if sys.platform == "win32" and isinstance(sandbox, dict):
            sandbox = dict(sandbox)
            sandbox.setdefault(
                "filesystem", "read_only" if sandbox.get("input_files") else "none"
            )
            if sandbox["filesystem"] != "host":
                sandbox.setdefault("network", "denied")
            params = {**params, "sandbox": sandbox}
        return cls.model_validate(params)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not _SERVER_NAME_RE.fullmatch(value):
            raise ValueError("name 只能包含字母、数字和下划线")
        return value


class MCPSettings(BaseModel):
    """MCP 配置文件的顶层结构。"""

    model_config = ConfigDict(extra="forbid")

    servers: tuple[MCPServerConfig, ...] = ()

    @field_validator("servers")
    @classmethod
    def reject_duplicate_names(
        cls,
        value: tuple[MCPServerConfig, ...],
    ) -> tuple[MCPServerConfig, ...]:
        names = [server.name for server in value]
        if len(names) != len(set(names)):
            raise ValueError("MCP Server 名称不能重复")
        return value


class MCPRemoteTool(BaseModel):
    """从 MCP Server 发现的原始工具描述。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )


class MCPServerStatus(BaseModel):
    """提供给 CLI 和测试的 MCP Server 状态快照。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    state: MCPServerState
    tool_names: tuple[str, ...] = ()
    error: str | None = None
    sandboxed: bool | None = None
    sandbox_backend: str | None = None
    handshake_ok: bool | None = None
    last_call_ok: bool | None = None


__all__ = [
    "MCPRemoteTool",
    "MCPServerConfig",
    "MCPServerState",
    "MCPServerStatus",
    "MCPSettings",
    "MCPTransport",
]
