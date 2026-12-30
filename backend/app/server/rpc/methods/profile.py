"""常用资料管理。只向发起请求的已验证桌面主窗口返回指定字段。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from app.memory.profile import ProfileConflict, ProfileInputError

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, JsonRpcError, RpcErrorCode

_DESKTOP_ONLY = "请在本机 TaskMind 桌面主窗口管理常用资料。"


class _List(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Read(_List):
    fields: list[str]


class _Update(_List):
    expected_revision: int
    changes: dict[str, str | None]


def _session(ctx: RpcContext) -> str | None:
    socket = ctx.connection
    session = getattr(socket, "desktop_session", None)
    if (
        isinstance(session, str)
        and session.strip()
        and getattr(socket, "is_closed", True) is False
    ):
        return session
    return None


def require_profile_desktop(ctx: RpcContext) -> str:
    session = _session(ctx)
    if session is None:
        raise JsonRpcError(INVALID_STATE, _DESKTOP_ONLY)
    return session


def _handler(schema: type[_List]):
    async def handle(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
        session = require_profile_desktop(ctx)

        def still_connected() -> bool:
            return _session(ctx) == session

        try:
            args = schema.model_validate(params)
            store = getattr(ctx.application, "profile_store", None)
            if store is None:
                raise JsonRpcError(INVALID_STATE, "当前平台或账户无法使用常用资料。")
            if isinstance(args, _Read):
                revision, values = await store.read(args.fields)
                result = {"revision": revision, "values": values}
            else:
                if isinstance(args, _Update):
                    revision, fields = await store.update(
                        args.changes,
                        expected_revision=args.expected_revision,
                        still_connected=still_connected,
                    )
                else:
                    revision, fields = await store.list_fields()
                result = {"revision": revision, "fields": list(fields)}
        except (ValidationError, ProfileInputError) as _error:
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS, "资料参数无效，请检查字段、内容及版本。"
            ) from None
        except ProfileConflict:
            raise JsonRpcError(INVALID_STATE, "资料已变更，请刷新后重试。") from None
        except JsonRpcError:
            raise
        except Exception:
            # 不能让带参数的第三方异常进入 dispatcher 的通用 traceback。
            raise JsonRpcError(INVALID_STATE, "常用资料暂时不可用。") from None
        if not still_connected():
            raise JsonRpcError(INVALID_STATE, _DESKTOP_ONLY)
        return result

    return handle


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("profile.list", _handler(_List))
    dispatcher.register("profile.read", _handler(_Read))
    dispatcher.register("profile.update", _handler(_Update))
