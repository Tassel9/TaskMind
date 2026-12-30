"""Skill 与 MCP 扩展管理 RPC。

Renderer 只提交结构化字段；Host 负责生成 SKILL.md / mcp.json、执行正式领域校验
并原子写入。MCP 新配置不会在正在运行的 Host 中偷偷启动，保存后明确要求重启。
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import ValidationError

from app.extensions import (
    ExtensionImportError,
    apply_import_plan,
    parse_import_plan,
)
from app.extensions.importer import mcp_validation_message
from app.mcp import (
    MCPConfigurationError,
    MCPConfigurationStore,
    MCPServerConfig,
    MCPServerStatus,
)
from app.mcp.commands import available_mcp_tools
from app.mcp.trust import host_execution
from app.sandbox import SandboxFilesystemMode, SandboxNetworkMode, SandboxSupervisor
from app.sandbox.authorization import digest
from app.sandbox.preflight import preflight_mcp
from app.skills import SkillScope

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import JsonRpcError, RpcErrorCode


async def extension_commands(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    """输入框只需可用能力的名称和说明。查询不启动服务，也不执行安装预检。"""

    del params
    app = ctx.application
    catalog = await app.skill_store.catalog() if app.skill_store is not None else ()
    skills = [
        {"name": item.name, "description": item.description, "scope": item.scope.value}
        for item in catalog
    ]
    try:
        tools = await available_mcp_tools(
            app.mcp_config_store, app.mcp_manager, app.tool_registry
        )
    except (MCPConfigurationError, OSError, UnicodeError):
        return {"skills": skills, "tools": [], "mcp_error": True}

    entries = []
    for name, tool in tools.items():
        # 远端说明长度不受限，菜单只取摘要，不携带工具参数或服务器配置。
        description = tool.definition.description.removeprefix(
            f"[MCP: {tool.server_name}] "
        )
        entries.append(
            {
                "name": name,
                "server": tool.server_name,
                "description": " ".join(description[:500].split()),
                "permission": tool.definition.permission.value,
            }
        )
    return {"skills": skills, "tools": entries, "mcp_error": bool(app.mcp_error)}


async def extension_list(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    del params
    skill_store = ctx.application.skill_store
    skills = await skill_store.managed_catalog() if skill_store is not None else ()
    diagnostics = skill_store.diagnostics() if skill_store is not None else ()

    config_store = ctx.application.mcp_config_store
    try:
        settings = await config_store.load()
        config_error = ctx.application.mcp_error
    except MCPConfigurationError as exc:
        settings = None
        config_error = str(exc)

    manager = ctx.application.mcp_manager
    statuses = {item.name: item for item in manager.statuses()} if manager else {}
    servers: list[dict[str, Any]] = []
    if settings is not None:
        supervisor = SandboxSupervisor(ctx.application.workspace_root)
        for config in settings.servers:
            # 重启前的握手和调用属于旧配置，不能算作新配置的验证结果。
            status = (
                None
                if config_store.restart_required(config.name)
                else statuses.get(config.name)
            )
            servers.append(
                await asyncio.to_thread(
                    _server_dict, config, config_store, supervisor, status
                )
            )

    return {
        "skills": [
            {
                "name": item.metadata.name,
                "description": item.metadata.description,
                "scope": item.metadata.scope.value,
                "location": str(item.metadata.location),
                "enabled": item.enabled,
            }
            for item in skills
        ],
        "skill_diagnostics": [
            {
                "name": item.name,
                "scope": item.scope.value,
                "location": item.location,
                "reason": item.reason,
            }
            for item in diagnostics
        ],
        "mcp": {
            "config_path": str(config_store.path),
            "error": config_error,
            "restart_required": config_store.has_pending_changes,
            "servers": servers,
        },
    }


async def extension_import_preview(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    """只解析并返回导入计划；不联网、不写文件、不执行命令。"""

    try:
        scope = SkillScope(str(params.get("skill_scope", "project")))
        permission = _import_permission(params)
        plan = parse_import_plan(
            _require_str(params, "input"),
            skill_scope=scope,
            mcp_permission=permission,
        )
    except (ValueError, ExtensionImportError) as exc:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    public = plan.public_dict()
    if plan.mcp_servers:
        supervisor = SandboxSupervisor(ctx.application.workspace_root)
        servers = {server.name: server for server in plan.mcp_servers}
        for item in public["items"]:
            if item["kind"] == "mcp":
                report = await asyncio.to_thread(
                    preflight_mcp, servers[item["name"]], supervisor
                )
                item["preflight"] = report.model_dump(mode="json")
    return {"plan": public}


async def extension_import_apply(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    """执行用户明确确认且指纹未变化的导入计划。"""

    if params.get("confirmed") is not True:
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            "必须先预览并明确确认导入",
        )
    skill_store = ctx.application.skill_store
    mcp_store = ctx.application.mcp_config_store
    if skill_store is None or mcp_store is None:
        raise JsonRpcError(RpcErrorCode.INTERNAL_ERROR, "Extension Store unavailable")
    try:
        scope = SkillScope(str(params.get("skill_scope", "project")))
        permission = _import_permission(params)
        plan = parse_import_plan(
            _require_str(params, "input"),
            skill_scope=scope,
            mcp_permission=permission,
        )
        if plan.fingerprint != _require_str(params, "fingerprint"):
            raise ExtensionImportError("导入内容已变化，请重新生成预览")
        # 整批先检查，避免其中一个 MCP 无效时已经下载并安装了 Skill。
        for server in plan.mcp_servers:
            await _require_supported(server, ctx)
        result = await apply_import_plan(
            plan,
            skill_store=skill_store,
            mcp_store=mcp_store,
        )
    except (
        ExtensionImportError,
        MCPConfigurationError,
        OSError,
        RuntimeError,
        ValueError,
    ) as exc:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    return result


async def skill_install(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    store = ctx.application.skill_store
    if store is None:
        raise JsonRpcError(RpcErrorCode.INTERNAL_ERROR, "Skill Store unavailable")
    name = _require_str(params, "name")
    description = _require_str(params, "description")
    instructions = _require_str(params, "instructions")
    try:
        scope = SkillScope(str(params.get("scope", SkillScope.PROJECT.value)))
        skill = await store.install(
            name=name,
            description=description,
            instructions=instructions,
            scope=scope,
        )
    except (ValueError, OSError) as exc:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    return {
        "skill": {
            "name": skill.metadata.name,
            "description": skill.metadata.description,
            "scope": skill.metadata.scope.value,
            "location": str(skill.metadata.location),
            "enabled": True,
        }
    }


async def skill_set_enabled(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    store = ctx.application.skill_store
    if store is None:
        raise JsonRpcError(RpcErrorCode.INTERNAL_ERROR, "Skill Store unavailable")
    try:
        entry = await store.set_enabled(
            name=_require_str(params, "name"),
            scope=SkillScope(_require_str(params, "scope")),
            enabled=_require_bool(params, "enabled"),
        )
    except (KeyError, ValueError, OSError, RuntimeError) as exc:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    return {
        "skill": {
            "name": entry.metadata.name,
            "description": entry.metadata.description,
            "scope": entry.metadata.scope.value,
            "location": str(entry.metadata.location),
            "enabled": entry.enabled,
        }
    }


async def skill_delete(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    store = ctx.application.skill_store
    if store is None:
        raise JsonRpcError(RpcErrorCode.INTERNAL_ERROR, "Skill Store unavailable")
    name = _require_str(params, "name")
    try:
        await store.delete(
            name=name,
            scope=SkillScope(_require_str(params, "scope")),
            enabled=_require_bool(params, "enabled"),
        )
    except (KeyError, ValueError, OSError) as exc:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    return {"deleted": True, "name": name}


def _installation(params: dict[str, Any]) -> MCPServerConfig:
    try:
        return MCPServerConfig.for_installation(params)
    except ValidationError as exc:
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS, mcp_validation_message(exc)
        ) from exc


async def _require_supported(server: MCPServerConfig, ctx: RpcContext) -> None:
    report = await asyncio.to_thread(
        preflight_mcp, server, SandboxSupervisor(ctx.application.workspace_root)
    )
    if not report.supported:
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            f"MCP {server.name} " + "；".join((*report.reasons, *report.suggestions)),
            report.model_dump(mode="json"),
        )


async def mcp_preflight(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    """预检与保存共用新安装默认值和启动策略，不写配置、不启动。"""
    report = await asyncio.to_thread(
        preflight_mcp,
        _installation(params),
        SandboxSupervisor(ctx.application.workspace_root),
    )
    return report.model_dump(mode="json")


async def mcp_add(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    server = _installation(params)
    await _require_supported(server, ctx)
    try:
        await ctx.application.mcp_config_store.add(server)
    except (ValueError, MCPConfigurationError, OSError) as exc:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    return await _saved_result(server, ctx)


async def _saved_result(server: MCPServerConfig, ctx: RpcContext) -> dict[str, Any]:
    store = ctx.application.mcp_config_store
    return {
        "server": await asyncio.to_thread(
            _server_dict,
            server,
            store,
            SandboxSupervisor(ctx.application.workspace_root),
        ),
        "restart_required": True,
        "config_path": str(store.path),
    }


async def _stored_server(
    params: dict[str, Any], store: MCPConfigurationStore
) -> MCPServerConfig:
    name = _require_str(params, "name")
    for server in (await store.load()).servers:
        if server.name == name:
            return server
    raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, f"找不到 MCP {name}")


async def mcp_set_enabled(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    store = ctx.application.mcp_config_store
    try:
        original = await _stored_server(params, store)
        enabled = _require_bool(params, "enabled")
        server = original.model_copy(update={"enabled": enabled})
        if enabled:
            await _require_supported(server, ctx)
        await store.replace(original, server)
    except (KeyError, ValueError, RuntimeError, OSError) as exc:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    return await _saved_result(server, ctx)


def _offline_config(server: MCPServerConfig) -> MCPServerConfig | None:
    policy = server.sandbox
    if policy.filesystem is SandboxFilesystemMode.HOST or (
        policy.network is SandboxNetworkMode.DENIED and not policy.allowed_domains
    ):
        return None
    offline = policy.model_copy(
        update={"network": SandboxNetworkMode.DENIED, "allowed_domains": ()}
    )
    return server.model_copy(update={"sandbox": offline})


async def mcp_set_offline(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    """仅修改用户确认的那一份配置的网络权限。"""
    store = ctx.application.mcp_config_store
    if params.get("confirmed") is not True:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "请先确认改为禁止联网")
    try:
        original = await _stored_server(params, store)
        server = _offline_config(original)
        if server is None or digest(original.model_dump(mode="json")) != _require_str(
            params, "revision"
        ):
            raise ValueError("服务配置已变化，请刷新后重新确认")
        await _require_supported(server, ctx)
        await store.replace(original, server)
    except (KeyError, ValueError, RuntimeError, OSError) as exc:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    return await _saved_result(server, ctx)


async def mcp_confirm_host(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    """用户看到的启动身份必须与保存确认时重新解析的身份一致。"""
    if params.get("confirmed") is not True:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "请先确认本机用户权限")
    store = ctx.application.mcp_config_store
    try:
        server = await _stored_server(params, store)
        if (
            not server.enabled
            or server.sandbox.filesystem is not SandboxFilesystemMode.HOST
        ):
            raise ValueError("请先选择已启用的 host 服务")
        execution = await asyncio.to_thread(
            host_execution, server, SandboxSupervisor(ctx.application.workspace_root)
        )
        if execution.signature != _require_str(params, "signature"):
            raise ValueError("服务程序或配置已变化，请刷新后重新确认")
        await store.confirm_host(server.name, execution.signature)
    except (KeyError, ValueError, RuntimeError, OSError) as exc:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    return {"name": server.name, "restart_required": True}


async def mcp_delete(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    name = _require_str(params, "name")
    try:
        await ctx.application.mcp_config_store.delete(name)
    except (KeyError, ValueError, MCPConfigurationError, OSError) as exc:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    return {"deleted": True, "name": name, "restart_required": True}


def _require_str(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, f"{key} is required")
    return value.strip()


def _require_bool(params: dict[str, Any], key: str) -> bool:
    value = params.get(key)
    if not isinstance(value, bool):
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, f"{key} must be boolean")
    return value


def _import_permission(params: dict[str, Any]) -> str:
    value = str(params.get("mcp_permission", "human_approval"))
    if value not in {"allowed", "human_approval", "forbidden"}:
        raise ValueError("mcp_permission is invalid")
    return value


def _server_dict(
    server: MCPServerConfig,
    store: MCPConfigurationStore,
    supervisor: SandboxSupervisor,
    status: MCPServerStatus | None = None,
) -> dict[str, Any]:
    report = preflight_mcp(server, supervisor)
    offline_revision = None
    offline = _offline_config(server)
    if (
        not report.supported
        and offline is not None
        and preflight_mcp(offline, supervisor).supported
    ):
        offline_revision = digest(server.model_dump(mode="json"))

    host = None
    if server.enabled and report.supported and report.backend == "host":
        try:
            execution = host_execution(server, supervisor)
            signature = execution.signature
            host = {
                "program": execution.program,
                "program_sha256": execution.program_sha256,
                "working_directory": execution.working_directory,
                "workspace": execution.workspace,
                "signature": signature,
                "confirmed": store.host_confirmed(server.name, signature),
            }
        except (OSError, ValueError, RuntimeError) as exc:
            # 单个程序不可读或变动时仍显示其他服务。
            report = report.model_copy(
                update={
                    "supported": False,
                    "reasons": (f"无法核验本机启动身份，{exc}",),
                    "suggestions": ("请检查程序和启动确认记录后刷新",),
                }
            )

    return {
        "name": server.name,
        "command": server.command,
        "argument_count": len(server.args),
        "cwd": server.cwd,
        "enabled": server.enabled,
        "permission": server.permission.value,
        "env_names": sorted(server.env),
        "sandbox": server.sandbox.model_dump(mode="json"),
        "preflight": report.model_dump(mode="json"),
        "offline_revision": offline_revision,
        "host": host,
        "sandboxed": status.sandboxed if status else None,
        "sandbox_backend": status.sandbox_backend if status else None,
        "handshake_ok": status.handshake_ok if status else None,
        "last_call_ok": status.last_call_ok if status else None,
        "state": status.state.value if status else "restart_required",
        "tool_names": list(status.tool_names) if status else [],
        "error": status.error if status else None,
    }


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("extension.commands", extension_commands)
    dispatcher.register("extension.list", extension_list)
    dispatcher.register("extension.import.preview", extension_import_preview)
    dispatcher.register("extension.import.apply", extension_import_apply)
    dispatcher.register("skill.install", skill_install)
    dispatcher.register("skill.set_enabled", skill_set_enabled)
    dispatcher.register("skill.delete", skill_delete)
    dispatcher.register("mcp.preflight", mcp_preflight)
    dispatcher.register("mcp.confirm_host", mcp_confirm_host)
    dispatcher.register("mcp.set_offline", mcp_set_offline)
    dispatcher.register("mcp.add", mcp_add)
    dispatcher.register("mcp.set_enabled", mcp_set_enabled)
    dispatcher.register("mcp.delete", mcp_delete)


__all__ = [
    "extension_commands",
    "extension_list",
    "extension_import_apply",
    "extension_import_preview",
    "mcp_add",
    "mcp_confirm_host",
    "mcp_delete",
    "mcp_preflight",
    "mcp_set_enabled",
    "mcp_set_offline",
    "register",
    "skill_delete",
    "skill_install",
    "skill_set_enabled",
]
