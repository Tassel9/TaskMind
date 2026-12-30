"""Local desktop controls for the per-run tool-result policy."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.context.desktop import BudgetConflict
from app.context.elastic import BudgetMode

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, JsonRpcError, RpcErrorCode
from .profile import _session


class _Get(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class _Update(_Get):
    mode: BudgetMode
    expected_revision: int = Field(strict=True, ge=0, lt=2**53 - 1)


def _handler(schema: type[_Get]):
    async def handle(params: dict[str, Any], ctx: RpcContext) -> dict[str, object]:
        session = _session(ctx)
        store = getattr(ctx.application, "context_budget", None)
        if session is None or store is None:
            raise JsonRpcError(INVALID_STATE, "请在本机桌面主窗口管理上下文。")

        def connected() -> bool:
            return session == _session(ctx)

        try:
            args = schema.model_validate(params)
            if isinstance(args, _Update):
                result = await store.update(
                    args.mode, args.expected_revision, connected
                )
            else:
                result = store.snapshot()
        except ValidationError:
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS, "请检查上下文策略和版本。"
            ) from None
        except BudgetConflict:
            raise JsonRpcError(
                INVALID_STATE, "设置已更改或由环境变量指定，请刷新。"
            ) from None
        except Exception:
            raise JsonRpcError(INVALID_STATE, "上下文设置暂时不可用。") from None
        if not connected():
            raise JsonRpcError(INVALID_STATE, "桌面会话已断开。")
        return result

    return handle


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("contextBudget.get", _handler(_Get))
    dispatcher.register("contextBudget.update", _handler(_Update))
