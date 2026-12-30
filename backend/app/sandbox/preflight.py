"""Compile MCP launch policy without starting a process or staging user data."""

from __future__ import annotations

import os
import re
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from .errors import SandboxPolicyError, SandboxUnavailableError
from .models import SandboxFilesystemMode as Filesystem
from .models import SandboxLaunchSpec
from .models import SandboxNetworkMode as Network
from .supervisor import SandboxSupervisor
from .windows import _MAX_BYTES, _MAX_FILES, BACKEND, checked_file

if TYPE_CHECKING:
    from app.mcp.models import MCPServerConfig


class MCPPreflight(BaseModel):
    """Only the public policy summary may travel over RPC."""

    model_config = ConfigDict(frozen=True)

    supported: bool
    backend: str
    workspace: str
    filesystem: Filesystem
    network: Network
    input_files: tuple[str, ...]
    supported_filesystems: tuple[Filesystem, ...]
    supported_networks: tuple[Network, ...]
    reasons: tuple[str, ...]
    suggestions: tuple[str, ...]

    def require_supported(self) -> None:
        if not self.supported:
            raise SandboxPolicyError("；".join((*self.reasons, *self.suggestions)))


_LAUNCHER = re.compile(
    r"(?:npx|npm|node|pnpm|yarn|uvx?|bunx?|py|pythonw?[\d.]*|pip[\d.]*|"
    r"cmd|powershell|pwsh|cscript|wscript|bash|wsl|javaw?|dotnet)"
    r"(?:\.exe|\.cmd|\.bat|\.ps1)?",
    re.IGNORECASE,
)


def _check_inputs(root: Path, names: tuple[str, ...]) -> None:
    if len(names) > _MAX_FILES:
        raise SandboxPolicyError(f"最多可指定 {_MAX_FILES} 个输入文件")
    if len({PureWindowsPath(name) for name in names}) != len(names):
        raise SandboxPolicyError("input_files 含重复路径")
    total = 0
    for name in names:
        try:
            total += checked_file(root, name).stat().st_size
        except (OSError, ValueError, SandboxPolicyError) as exc:
            raise SandboxPolicyError(f"输入文件不可用 {name!r} ({exc})") from exc
        if total > _MAX_BYTES:
            raise SandboxPolicyError("输入文件合计超过 8 MiB")


def _launch_environment(config: MCPServerConfig) -> dict[str, str]:
    """预检也会搜索 PATH 和解析 HOME，先拒绝远端共享。"""
    from app.mcp.client import _resolve_environment

    env = _resolve_environment(config)
    if any(
        not key or "=" in key or "\x00" in key or "\x00" in value
        for key, value in env.items()
    ):
        raise SandboxPolicyError("环境变量名或值无效")
    roots = [env.get("HOME", "")]
    if not Path(config.command).is_absolute():
        roots.extend(env.get("PATH", "").split(os.pathsep))
    if any(path.strip('"').replace("/", "\\").startswith("\\\\") for path in roots):
        raise SandboxPolicyError("预检不访问 PATH 或 HOME 中的远程共享路径")
    return env


def _compile(
    config: MCPServerConfig,
    supervisor: SandboxSupervisor,
) -> tuple[MCPPreflight, SandboxLaunchSpec | None]:
    sandbox = config.sandbox
    host = sandbox.filesystem is Filesystem.HOST
    reasons: list[str] = []
    suggestions: list[str] = []
    launch = None
    backend = "host" if host else supervisor.native_backend_name
    filesystems: tuple[Filesystem, ...] = ()
    networks: tuple[Network, ...] = ()
    if host:
        filesystems = (Filesystem.HOST,)
        networks = (Network.UNRESTRICTED,)
        if (
            sandbox.network is not Network.UNRESTRICTED
            or sandbox.input_files
            or sandbox.readable_roots
            or sandbox.writable_roots
            or sandbox.allowed_domains
        ):
            reasons.append("host 在本机用户权限下执行，无法强制文件或网络限制")
            suggestions.append("需要限制时请选择隔离模式")
    elif backend == BACKEND:
        filesystems = (
            Filesystem.NONE,
            Filesystem.READ_ONLY,
            Filesystem.WORKSPACE_WRITE,
        )
        networks = (Network.DENIED,)
        if sandbox.network is not Network.DENIED or sandbox.allowed_domains:
            reasons.append("Windows 隔离模式只支持禁止联网 (network=denied)")
            suggestions.append("请设为禁止联网并移除域名列表")
        if config.env:
            reasons.append("Windows 隔离模式不支持自定义环境变量")
            suggestions.append("请移除环境变量")
        if _LAUNCHER.fullmatch(PureWindowsPath(config.command).name):
            reasons.append("Windows 隔离模式不支持该启动器")
            suggestions.append("请直接选择自包含的原生 MCP .exe")
        if sandbox.readable_roots or sandbox.writable_roots:
            reasons.append("Windows 隔离模式不支持开放整个目录")
            suggestions.append("请改为逐项指定 input_files")
        if sandbox.filesystem is Filesystem.NONE and sandbox.input_files:
            reasons.append("filesystem=none 与 input_files 冲突")
            suggestions.append("请移除输入文件或选择只读副本")
        elif sandbox.input_files:
            try:
                _check_inputs(supervisor.workspace_root, sandbox.input_files)
            except SandboxPolicyError as exc:
                reasons.append(str(exc))
                suggestions.append("请指定工作区内已有的普通文件，使用相对路径")
    else:
        reasons.append("当前平台没有可用的原生隔离后端")
        suggestions.append("请在支持 Windows AppContainer 的系统上运行")

    if any(
        "\x00" in field for field in (config.command, *config.args, config.cwd or "")
    ):
        reasons.append("程序、参数或工作目录包含空字符")
        suggestions.append("请移除空字符")
    if any(
        path.replace("/", "\\").startswith("\\\\")
        for path in (config.command, config.cwd or "")
    ):
        reasons.append("预检不访问远程共享路径")
        suggestions.append("请选择本地程序和工作目录")
    if not reasons:
        try:
            launch = supervisor.prepare_launch(
                command=config.command,
                args=config.args,
                env=_launch_environment(config),
                cwd=config.cwd,
                config=sandbox,
            )
        except SandboxUnavailableError as exc:
            reasons.append(str(exc))
            suggestions.append("请先安装或修复隔离执行器，再重新预检")
        except (RuntimeError, OSError, ValueError, KeyError) as exc:
            reasons.append(str(exc))
            suggestions.append(
                "请检查本地程序路径、工作目录和环境变量引用"
                if host
                else "请检查自包含原生 .exe 的路径及工作区内的目录"
            )
    return MCPPreflight(
        supported=not reasons,
        backend=backend,
        workspace=str(supervisor.workspace_root),
        filesystem=sandbox.filesystem,
        network=sandbox.network,
        input_files=sandbox.input_files,
        supported_filesystems=filesystems,
        supported_networks=networks,
        reasons=tuple(reasons),
        suggestions=tuple(suggestions),
    ), launch


def preflight_mcp(
    config: MCPServerConfig, supervisor: SandboxSupervisor
) -> MCPPreflight:
    return _compile(config, supervisor)[0]


def prepare_mcp_launch(
    config: MCPServerConfig, supervisor: SandboxSupervisor
) -> SandboxLaunchSpec:
    report, launch = _compile(config, supervisor)
    report.require_supported()
    assert launch is not None
    return launch
