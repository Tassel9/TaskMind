"""模型设置 RPC：读取、保存与官方端点连接测试。"""

from __future__ import annotations

import asyncio
from typing import Any

from app.model_settings import ModelSettingsUpdate, ProviderSettingsUpdate
from app.models.basalt import LOCAL_PROVIDERS, discover_basalt
from app.models.basalt_launcher import PROFILES, launcher
from app.models.errors import ModelAdapterError
from app.models.selection import ModelSelection, model_options

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, JsonRpcError, RpcErrorCode
from .profile import _session


def _desktop(ctx: RpcContext) -> None:
    if not _session(ctx):
        raise JsonRpcError(INVALID_STATE, "请在本机桌面主窗口选择对话模型。")


def chat_selection(
    raw: Any, ctx: RpcContext,
) -> ModelSelection | None:
    if raw is None:
        if getattr(ctx.application, "needs_model_setup", False):
            raise JsonRpcError(
                INVALID_STATE,
                "请先选择本机模型，或在「设置 → 模型」中保存配置并重启本地服务。",
            )
        return None
    _desktop(ctx)
    try:
        selection = ModelSelection.model_validate(raw)
        config = ctx.application.registry.configured()[selection.provider]
        if selection.provider in LOCAL_PROVIDERS:
            if _switching(ctx):
                raise JsonRpcError(INVALID_STATE, "正在切换本机模型，请稍候。")
            if selection.model != config.model:
                raise ValueError
        selection.extra_body(config.api_style)
        return selection
    except (KeyError, ValueError):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS, "模型、服务商或思考深度不可用，请重新选择。"
        ) from None


def _switching(ctx: RpcContext) -> bool:
    host = getattr(ctx, "workspace_host", None)
    return bool(host and host.basalt_switching)


def _busy(ctx: RpcContext) -> bool:
    host = getattr(ctx, "workspace_host", None)
    if not host:
        return False
    app = ctx.application
    return bool(
        app.run_manager.active_run_ids or app.conversation_service.inboxes.busy
        or app.automation_scheduler.busy or host.background()
        or any(a.post_run_processor.active_count for a, _ in host.instances.values())
    )


async def _refresh(ctx: RpcContext) -> None:
    app = ctx.application
    host = getattr(ctx, "workspace_host", None)
    others = tuple(
        (other.registry, other.model_capabilities)
        for other, _ in (host.instances.values() if host else ())
        if other is not app
    )
    await discover_basalt(
        app.registry, app.model_capabilities, other_workspaces=others,
    )


async def activate_local(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    """Switch only a host-installed profile, never a caller-supplied command."""
    _desktop(ctx)
    provider = params.get("provider")
    if (
        set(params) != {"provider"} or not isinstance(provider, str)
        or provider not in PROFILES
    ):
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "本机模型无效。")
    host, app = ctx.workspace_host, ctx.application
    ctl = launcher()
    if not host or not ctl or provider not in ctl.providers:
        raise JsonRpcError(INVALID_STATE, "当前桌面未启用该本机模型。")
    if _switching(ctx):
        raise JsonRpcError(INVALID_STATE, "正在切换本机模型，请稍候。")
    if _busy(ctx):
        raise JsonRpcError(INVALID_STATE, "有任务正在运行，请结束后再切换本机模型。")

    host.basalt_switching = True
    try:
        success = await asyncio.to_thread(ctl.switch, provider)
        await _refresh(ctx)
        active = app.registry.configured().get(provider)
        if not success or not active or active.model != PROFILES[provider][1]:
            raise JsonRpcError(
                INVALID_STATE,
                "模型未能就绪，请检查 Basalt 服务、模型文件和显存后重试。"
            )
        return await model_settings_options({}, ctx)
    finally:
        host.basalt_switching = False


async def model_settings_options(
    params: dict[str, Any], ctx: RpcContext
) -> dict[str, Any]:
    _desktop(ctx)
    app = ctx.application
    if params == {"discover_local": True}:
        if _switching(ctx):
            raise JsonRpcError(INVALID_STATE, "正在切换本机模型，请稍候。")
        # Do not retire a client during another workspace's active stream.
        if not _busy(ctx):
            await _refresh(ctx)
        params = {}
    configs = app.registry.configured()

    def option(provider: str, model: str) -> dict:
        candidate = ModelSelection(provider=provider, model=model)
        return {
            "provider": provider, "model": model,
            "efforts": list(candidate.efforts(configs[provider].api_style)),
        }

    # Use live settings only. Saved edits may still be awaiting a host restart.
    pairs = dict.fromkeys(
        (provider, model)
        for provider, config in configs.items()
        for model in model_options(config)
    )
    if app.provider in configs:
        pairs[app.provider, app.model] = None
    rows = [option(p, m) for p, m in pairs]
    for row in rows:
        if row["provider"] in LOCAL_PROVIDERS:
            row["local_state"] = "loaded"
    # Inactive installations are menu entries, never routable adapters.
    ctl = launcher()
    if ctl:
        for provider in ctl.providers:
            if provider not in configs:
                rows.append({
                    "provider": provider, "model": PROFILES[provider][1],
                    "efforts": [], "local_state": "stopped",
                })
    result = {
        "default": {"provider": app.provider, "model": app.model},
        "options": rows,
    }
    if params:
        custom = chat_selection(params, ctx)
        assert custom is not None
        result["custom"] = option(custom.provider, custom.model)
    return result


def _invalid_params() -> JsonRpcError:
    # ValidationError and provider exceptions may include the submitted API key.
    return JsonRpcError(
        RpcErrorCode.INVALID_PARAMS, "模型设置无效，请检查模型 ID、端点格式和密钥。"
    )


def _view(ctx: RpcContext) -> dict[str, Any]:
    application = ctx.application
    background_busy = bool(ctx.workspace_host and ctx.workspace_host.background())
    result = application.model_settings_service.view(
        active_provider=application.provider,
        active_model=application.model,
        active_roles=application.active_model_roles,
    )
    if application.model_settings_service.has_pending_changes:
        result["restart_required"] = True
    elif getattr(application, "needs_model_setup", False):
        # 首次打开时的表单默认值尚未保存，直接重启无法启用模型。
        result["restart_required"] = (
            application.model_settings_service.store.path.is_file()
            and any(
                p["configured"] and p["provider"] == result["default_provider"]
                for p in result["providers"]
            )
        )
    active_run_ids = application.run_manager.active_run_ids
    result.update(
        {
            "restart_supported": application.host_restart_callback is not None,
            "restart_blocked_by_run_ids": list(active_run_ids),
            "restart_blocked_by_workspace": background_busy,
            "can_restart": (
                application.host_restart_callback is not None
                and not active_run_ids
                and not background_busy
            ),
        }
    )
    return result


async def model_settings_get(
    params: dict[str, Any], ctx: RpcContext
) -> dict[str, Any]:
    return _view(ctx)


async def model_settings_update(
    params: dict[str, Any], ctx: RpcContext
) -> dict[str, Any]:
    try:
        update = ModelSettingsUpdate.model_validate(params)
        ctx.application.model_settings_service.save(update)
    except (TypeError, ValueError):
        raise _invalid_params() from None
    return _view(ctx)


async def model_settings_test(
    params: dict[str, Any], ctx: RpcContext
) -> dict[str, Any]:
    try:
        provider = ProviderSettingsUpdate.model_validate(params)
        return await ctx.application.model_settings_service.test(provider)
    except (TypeError, ValueError):
        raise _invalid_params() from None
    except ModelAdapterError:
        raise JsonRpcError(INVALID_STATE, "模型连接失败，请检查模型和密钥。") from None


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("model_settings.options", model_settings_options)
    dispatcher.register("model_settings.activate_local", activate_local)
    dispatcher.register("model_settings.get", model_settings_get)
    dispatcher.register("model_settings.update", model_settings_update)
    dispatcher.register("model_settings.test", model_settings_test)
