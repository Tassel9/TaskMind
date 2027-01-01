"""Switch the verified desktop to a separate workspace application."""

from __future__ import annotations

import asyncio
from typing import Any

from app.server.workspaces import WorkspaceCatalog

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, JsonRpcError, RpcErrorCode
from .profile import _session


def _require_desktop(ctx: RpcContext) -> None:
    if not _session(ctx):
        raise JsonRpcError(INVALID_STATE, "请在本机桌面主窗口管理工作区。")


def register(dispatcher: RpcDispatcher, catalog: WorkspaceCatalog | None) -> None:
    async def current(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
        _require_desktop(ctx)
        root = str(ctx.application.workspace_root)
        info = catalog.describe() if catalog else {
            "root": root, "default": root, "recent": [],
        }
        return {
            **info,
            "switchable": bool(
                catalog and (catalog.host or ctx.application.host_restart_callback)
            ),
        }

    async def switch(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
        _require_desktop(ctx)
        app = ctx.application
        restart = app.host_restart_callback
        if not catalog or not (catalog.host or restart):
            raise JsonRpcError(INVALID_STATE, "当前服务不支持切换工作区。")
        if params.get("current") != str(catalog.root) or catalog.pending:
            raise JsonRpcError(INVALID_STATE, "工作区已变更，重新连接后再试。")
        try:
            target = catalog.validate(params.get("path"))
        except (OSError, ValueError) as exc:
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
        if target == catalog.root:
            return {"root": str(target), "switching": False}
        if catalog.host:
            catalog.pending = True
            try:
                await catalog.host.select(target, ctx.connection)
                return {
                    **catalog.describe(), "switchable": True, "switching": False,
                }
            finally:
                catalog.pending = False
        if (
            app.run_manager.active_run_ids
            or app.conversation_service.inboxes.busy
            or dispatcher.in_flight > 1
            or app.automation_scheduler.busy
        ):
            raise JsonRpcError(
                INVALID_STATE, "当前工作区有任务或操作进行中，请稍后切换。"
            )

        # No await between checking for work and sealing admission. The old
        # Application, including every pending job, keeps its original root.
        try:
            catalog.remember(target)
        except OSError as exc:
            raise JsonRpcError(INVALID_STATE, "无法保存工作区，请检查权限。") from exc
        catalog.pending = True
        app.automation_scheduler.pause_dispatch()
        asyncio.get_running_loop().call_later(0.25, restart)
        return {"root": str(target), "switching": True}

    dispatcher.register("workspace.get", current)
    dispatcher.register("workspace.switch", switch)
