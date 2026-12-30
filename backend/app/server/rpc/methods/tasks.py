"""task RPC methods（Plan Mode V1 最小接口）。

- ``task.list``：按会话列出任务；
- ``task.get``：按 ID / 前缀获取任务详情；
- ``task.plan_accept``：PENDING → ACTIVE（用户接受计划）；
- ``task.plan_reject``：PENDING → CANCELLED（用户拒绝计划）。

只有 PENDING 任务可以被 accept / reject；已 ACTIVE / COMPLETED / CANCELLED
的任务不允许再次操作（由 FileTaskStore 在锁内校验）。
"""

from __future__ import annotations

from typing import Any

from app.task import Task

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import (
    INVALID_STATE,
    RESOURCE_NOT_FOUND,
    JsonRpcError,
    RpcErrorCode,
)


def _visible_task(task: Task, ctx: RpcContext) -> Task:
    """普通连接保留任务进度，跨会话授权和冻结输入只返回已验证的桌面。"""
    socket = ctx.connection
    session = getattr(socket, "desktop_session", None)
    if (
        isinstance(session, str)
        and session.strip()
        and getattr(socket, "is_closed", True) is False
    ):
        return task
    # 可选字段为空时由 Task 排除。仅裁剪响应副本，原任务仍用于后续核验。
    return task.model_copy(update={"delivery": None, "dependencies": ()})


async def task_get(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    task_id = _require_str(params, "task_id")
    task = await ctx.application.task_store.resolve(task_id)
    if task is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "task not found")
    return {"task": _visible_task(task, ctx)}


async def task_list(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    """只返回指定会话私有的任务，供 Desktop 展示当前会话进度。"""

    conversation_id = _require_str(params, "conversation_id")
    raw_limit = params.get("limit", 20)
    if not isinstance(raw_limit, int) or isinstance(raw_limit, bool):
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "limit must be an integer")
    if raw_limit < 1 or raw_limit > 100:
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            "limit must be between 1 and 100",
        )
    tasks = await ctx.application.task_store.list(
        limit=raw_limit,
        owner_conversation_id=conversation_id,
    )
    return {"tasks": tuple(_visible_task(task, ctx) for task in tasks)}


async def task_plan_accept(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    task_id = _require_str(params, "task_id")
    try:
        task = await ctx.application.task_store.plan_accept(task_id)
    except KeyError as exc:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "task not found") from exc
    except ValueError as exc:
        raise JsonRpcError(INVALID_STATE, str(exc)) from exc
    return {"task": _visible_task(task, ctx)}


async def task_plan_reject(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    task_id = _require_str(params, "task_id")
    try:
        task = await ctx.application.task_store.plan_reject(task_id)
    except KeyError as exc:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "task not found") from exc
    except ValueError as exc:
        raise JsonRpcError(INVALID_STATE, str(exc)) from exc
    return {"task": _visible_task(task, ctx)}


def _require_str(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, f"{key} is required")
    return value


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("task.list", task_list)
    dispatcher.register("task.get", task_get)
    dispatcher.register("task.plan_accept", task_plan_accept)
    dispatcher.register("task.plan_reject", task_plan_reject)
