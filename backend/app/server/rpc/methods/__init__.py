"""RPC methods 注册。"""

from __future__ import annotations

from app.server.workspaces import WorkspaceCatalog

from ..dispatcher import RpcDispatcher
from . import (
    approvals,
    artifacts,
    automations,
    computer,
    connectors,
    context_budget,
    conversations,
    dependencies,
    extensions,
    mandates,
    memories,
    model_settings,
    preferences,
    profile,
    runs,
    subagents,
    system,
    tasks,
    trace,
    uploads,
    workspaces,
)


def build_dispatcher(catalog: WorkspaceCatalog | None = None) -> RpcDispatcher:
    """构建并注册全部 RPC method（显式注册，不动态调用）。"""

    dispatcher = RpcDispatcher(catalog)
    workspaces.register(dispatcher, catalog)
    uploads.register(dispatcher)
    system.register(dispatcher)
    subagents.register(dispatcher)
    conversations.register(dispatcher)
    runs.register(dispatcher)
    trace.register(dispatcher)
    automations.register(dispatcher)
    approvals.register(dispatcher)
    artifacts.register(dispatcher)
    tasks.register(dispatcher)
    dependencies.register(dispatcher)
    computer.register(dispatcher)
    connectors.register(dispatcher)
    context_budget.register(dispatcher)
    mandates.register(dispatcher)
    memories.register(dispatcher)
    preferences.register(dispatcher)
    profile.register(dispatcher)
    extensions.register(dispatcher)
    model_settings.register(dispatcher)
    return dispatcher


__all__ = ["build_dispatcher"]
