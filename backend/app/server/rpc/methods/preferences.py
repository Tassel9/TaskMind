"""Desktop owner controls. Learning evidence must come from verified chat turns."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.memory.preferences.store import PreferenceConflict

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, JsonRpcError, RpcErrorCode
from .profile import _session

_DESKTOP_ONLY = "请在本机 TaskMind 桌面主窗口管理习惯和偏好。"
# Keep the desktop contract stable even after rolling back a partition that
# contains host-only alias links.
_PUBLIC_ITEM_KEYS = frozenset(
    "id scope field revision value source state auto_paused strategies "
    "support choices corrections updated_at".split()
)


class _List(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Evidence(_List):
    item_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    expected_revision: int = Field(ge=0, lt=2**63 - 1)


class _Change(_List):
    action: Literal[
        "enable",
        "disable",
        "auto_on",
        "auto_off",
        "forget",
        "stop",
        "resume",
        "pause_auto",
        "allow_auto",
        "withdraw",
    ]
    expected_revision: int = Field(ge=0, lt=2**63 - 1)
    item_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    evidence_position: int | None = Field(default=None, ge=1, le=16)

    @model_validator(mode="after")
    def check_target(self) -> _Change:
        global_action = self.action in ("enable", "disable", "auto_on", "auto_off")
        if global_action != (self.item_id is None):
            raise ValueError("偏好操作与目标不匹配。")
        if (self.action == "withdraw") != (self.evidence_position is not None):
            raise ValueError("偏好操作与学习记录不匹配。")
        return self


def require_preference_desktop(ctx: RpcContext) -> str:
    session = _session(ctx)
    if session is None:
        raise JsonRpcError(INVALID_STATE, _DESKTOP_ONLY)
    return session


def _handler(schema: type[_List]):
    async def handle(params: dict[str, Any], ctx: RpcContext) -> dict:
        session = require_preference_desktop(ctx)

        def still_connected() -> bool:
            return _session(ctx) == session

        try:
            args = schema.model_validate(params)
        except ValidationError:
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS, "请检查偏好操作、记录和版本。"
            ) from None
        store = getattr(ctx.application, "preference_store", None)
        if store is None:
            raise JsonRpcError(INVALID_STATE, "当前平台或账户无法使用习惯和偏好。")
        try:
            if isinstance(args, _Change):
                result = await store.change(
                    args.action,
                    args.expected_revision,
                    args.item_id,
                    evidence_position=args.evidence_position,
                    still_connected=still_connected,
                )
            elif isinstance(args, _Evidence):
                result = await store.evidence(
                    args.item_id,
                    args.expected_revision,
                    still_connected=still_connected,
                )
            else:
                result = await store.snapshot()
        except PreferenceConflict:
            raise JsonRpcError(INVALID_STATE, "偏好已变更，请刷新后重试。") from None
        except Exception:
            # Keep decrypted data out of the generic dispatcher's exception logs.
            raise JsonRpcError(INVALID_STATE, "习惯和偏好暂时不可用。") from None
        if not still_connected():
            raise JsonRpcError(INVALID_STATE, _DESKTOP_ONLY)
        if isinstance(args, _Evidence):
            return result
        return {
            "enabled": result["enabled"],
            "auto_apply": result["auto_apply"],
            "revision": result["revision"],
            "items": [
                {k: v for k, v in row.items() if k in _PUBLIC_ITEM_KEYS}
                for row in result["items"]
            ],
        }

    return handle


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("preference.list", _handler(_List))
    dispatcher.register("preference.evidence", _handler(_Evidence))
    dispatcher.register("preference.change", _handler(_Change))
