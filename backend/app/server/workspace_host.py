"""Keep the desktop socket and bind each project to its own Application and hub."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI

from app.application import Application
from app.models.basalt import discover_basalt

from .rpc import (
    INVALID_STATE,
    JsonRpcError,
    RpcBroadcastEventHandler,
    RpcConnection,
    RpcHub,
)
from .workspaces import WorkspaceCatalog

logger = logging.getLogger(__name__)


async def start_workspace(app: Application, hub: RpcHub, discover: bool) -> None:
    await app.start()
    if app.desktop_approval_gate is not None:
        app.desktop_approval_gate.set_broadcaster(hub.broadcast)
    if app.artifact_service is not None:
        app.artifact_service.set_broadcaster(hub.broadcast)
    if discover:
        await discover_basalt(app.registry, app.model_capabilities)


class WorkspaceHost:
    def __init__(
        self,
        server: FastAPI,
        catalog: WorkspaceCatalog,
        factory: Callable[[Path], Application],
        discover: bool,
    ):
        self.state = server.state
        self.catalog = catalog
        self.factory = factory
        self.discover = discover
        self.basalt_switching = False
        self.instances = {catalog.root: (self.current, self.state.hub)}
        self.requests: Counter[Application] = Counter()
        self.closing: dict[Path, asyncio.Task[None]] = {}

    @property
    def current(self) -> Application:
        return self.state.application

    def busy(self, app: Application) -> bool:
        return bool(
            self.requests[app]
            or app.run_manager.active_run_ids
            or app.conversation_service.inboxes.busy
            or app.automation_scheduler.busy
        )

    def background(self) -> list[str]:
        return [
            str(root) for root, (app, _) in self.instances.items()
            if app is not self.current and self.busy(app)
        ]

    async def select(self, root: Path, connection: RpcConnection) -> None:
        previous, old_hub = self.current, self.state.hub
        if connection.connector_requests:
            raise JsonRpcError(INVALID_STATE, "正在处理账户连接，请稍后切换。")
        cached = self.instances.get(root)
        created = None
        try:
            if cached:
                target, hub = cached
            else:
                if root in self.closing:
                    # Reopening this exact database must wait for its owner.
                    await asyncio.shield(self.closing[root])
                target = created = self.factory(root)
                target.desktop_approval = True
                target.host_restart_callback = previous.host_restart_callback
                target.set_workspace_foreground(False)
                hub = RpcHub()
                target.shared_event_handler = RpcBroadcastEventHandler(hub)
                await start_workspace(target, hub, self.discover)
            if connection.is_closed or self.catalog.validate(str(root)) != root:
                raise ValueError("workspace unavailable")
            self.catalog.remember(root)
        except BaseException as exc:
            if created:
                await created.close()
            if not isinstance(exc, Exception):
                raise
            logger.warning("Workspace selection failed (%s)", type(exc).__name__)
            raise JsonRpcError(
                INVALID_STATE, "无法打开工作区，请检查目录权限或其他实例占用。"
            ) from None

        # Do not mutate the old root. Long-running handlers keep their original
        # Application, event hub, data stores and tool registry until they finish.
        previous.set_workspace_foreground(False)
        target.set_workspace_foreground(True)
        self.instances[root] = (target, hub)
        self.catalog.root = root
        self.state.application, self.state.hub = target, hub
        connection.switch_workspace(target, hub)
        await hub.register(connection)
        await old_hub.retire(connection)

        # Keep one warm return path. Never close a project while a request, run
        # or queued follow-up still owns it.
        for path, (app, _) in list(self.instances.items()):
            if (
                app is target or app is previous or self.busy(app)
                or app.post_run_processor.active_count
            ):
                continue
            del self.instances[path]
            self.closing[path] = asyncio.create_task(self._release(path, app))

    async def _release(self, path: Path, app: Application) -> None:
        try:
            await app.close()
        except Exception as exc:
            logger.error("Workspace cleanup failed (%s)", type(exc).__name__)
        finally:
            self.closing.pop(path, None)

    async def close(self) -> None:
        await asyncio.gather(
            *self.closing.values(),
            *(app.close() for app, _ in self.instances.values()),
        )
