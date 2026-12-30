"""Owner-only settings and child receipts for ordinary desktop chats."""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, RESOURCE_NOT_FOUND, JsonRpcError, RpcErrorCode
from .profile import _session

_DESKTOP_ONLY = "请在本机 TaskMind 桌面主窗口管理多 Agent 协作。"


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _List(_Params):
    conversation_id: str | None = Field(default=None, min_length=1, max_length=512)
    parent_run_id: str | None = Field(default=None, min_length=1, max_length=512)


class _Configure(_Params):
    enabled: bool
    full: bool = False


class _Cancel(_Params):
    conversation_id: str = Field(min_length=1, max_length=512)
    job_id: str = Field(pattern=r"^[a-f0-9]{32}$")


async def _apply(ctx, control, args, connected):
    # Serialize command boundaries only. Inference is always outside this lock.
    async with control.lock:
        if not connected() or control.closed:
            raise JsonRpcError(INVALID_STATE, _DESKTOP_ONLY)
        if isinstance(args, _Configure):
            if args.full and not args.enabled:
                raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "请检查协作设置。")
            await control.configure(args.enabled, args.full, connected)
            return await control.snapshot()
        owner = args.conversation_id
        if owner and await ctx.application.conversation_store.get(owner) is None:
            raise JsonRpcError(RESOURCE_NOT_FOUND, "找不到该会话。")
        if isinstance(args, _Cancel):
            await control.cancel(owner, args.job_id, connected)
            return await control.snapshot(owner)
        if args.parent_run_id and not owner:
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "请指定会话。")
        return await control.snapshot(owner, args.parent_run_id)


def _handler(schema: type[_Params]):
    async def handle(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
        session = _session(ctx)
        control = getattr(ctx.application, "subagents", None)
        if not session or control is None:
            raise JsonRpcError(INVALID_STATE, _DESKTOP_ONLY)

        def connected():
            return _session(ctx) == session

        try:
            args = schema.model_validate(params)
            # A socket closing after the SQLite commit must not leave live tools
            # out of sync with the saved preference and cancellation receipts.
            command = asyncio.create_task(_apply(ctx, control, args, connected))
            try:
                result = await asyncio.shield(command)
            except asyncio.CancelledError:
                await asyncio.gather(command, return_exceptions=True)
                raise
        except ValidationError:
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS, "请检查会话、子任务或协作设置。"
            ) from None
        except PermissionError:
            raise JsonRpcError(
                INVALID_STATE, "当前会话或子任务已不可用，请刷新。"
            ) from None
        except JsonRpcError:
            raise
        except Exception:
            # No task material in the dispatcher's generic exception logs.
            raise JsonRpcError(INVALID_STATE, "多 Agent 协作暂时不可用。") from None
        if not connected():
            raise JsonRpcError(INVALID_STATE, _DESKTOP_ONLY)
        return result

    return handle


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("subagent.list", _handler(_List))
    dispatcher.register("subagent.configure", _handler(_Configure))
    dispatcher.register("subagent.cancel", _handler(_Cancel))
