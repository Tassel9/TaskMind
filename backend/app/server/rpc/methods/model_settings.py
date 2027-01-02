"""模型设置 RPC：读取、保存与官方端点连接测试。"""

from __future__ import annotations

from typing import Any

from app.model_settings import ModelSettingsUpdate, ProviderSettingsUpdate
from app.models.basalt import LOCAL_QWEN, discover_basalt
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
        if selection.provider == LOCAL_QWEN and selection.model != config.model:
            raise ValueError
        selection.extra_body(config.api_style)
        return selection
    except (KeyError, ValueError):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS, "模型、服务商或思考深度不可用，请重新选择。"
        ) from None


async def model_settings_options(
    params: dict[str, Any], ctx: RpcContext
) -> dict[str, Any]:
    _desktop(ctx)
    app = ctx.application
    if params == {"discover_local": True}:
        await discover_basalt(app.registry, app.model_capabilities)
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
    result = {
        "default": {"provider": app.provider, "model": app.model},
        "options": [option(p, m) for p, m in pairs],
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
    dispatcher.register("model_settings.get", model_settings_get)
    dispatcher.register("model_settings.update", model_settings_update)
    dispatcher.register("model_settings.test", model_settings_test)
