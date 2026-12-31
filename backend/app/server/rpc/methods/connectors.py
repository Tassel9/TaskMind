"""显式、仅桌面会话可用的连接管理接口。无模型工具或广播入口。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    ValidationError,
)

from app.connectors.gmail import GmailError
from app.connectors.store import ConnectorError

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, JsonRpcError, RpcErrorCode

logger = logging.getLogger(__name__)
ID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Confirm(Params):
    confirmed: StrictBool


class Connect(Confirm):
    provider: Literal["workspace", "gmail", "qqmail"]


class BindQQ(Confirm):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    account: SecretStr = Field(min_length=1, max_length=128, repr=False)
    code: SecretStr = Field(min_length=1, max_length=128, repr=False)


class Account(Params):
    connection_id: ID


class ConfirmAccount(Account, Confirm):
    pass


class Grant(ConfirmAccount):
    expires_at: datetime
    background: StrictBool
    path: Annotated[str, Field(min_length=1, max_length=1024)] | None = None
    selection_id: ID | None = None


class Granted(Params):
    grant_id: ID


async def _invoke(
    method: str, args: Params, ctx: RpcContext, session: str
) -> dict[str, Any]:
    service = ctx.application.connectors
    if isinstance(args, Confirm) and not args.confirmed:
        raise ConnectorError("请先明确确认本次操作。")
    if isinstance(args, Connect):
        return {"connection_id": await service.start(args.provider)}
    if isinstance(args, BindQQ):
        cid = await service.bind_qq(
            args.account.get_secret_value(), args.code.get_secret_value()
        )
        return {"connection_id": cid}
    if isinstance(args, Grant):
        gid = await service.create_grant(
            session,
            args.connection_id,
            path=args.path,
            selection_id=args.selection_id,
            background=args.background,
            expires_at=args.expires_at,
        )
        return {"grant_id": gid}
    if isinstance(args, Account):
        if method == "resources.recent":
            rows = await service.recent(session, args.connection_id)
            return {"candidates": rows}
        if method == "resources.clear":
            service.clear(session, args.connection_id)
        else:
            await service.disconnect(args.connection_id)
        return {"ok": True}
    if isinstance(args, Granted):
        if method == "resources.observe":
            return await service.observe(args.grant_id, background=False)
        await service.revoke(args.grant_id)
        return {"ok": True}
    return await service.overview()


def _handler(method: str, schema: type[Params]):
    async def handle(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
        socket = ctx.connection
        session = socket.desktop_session
        if not session or socket.is_closed:
            raise JsonRpcError(INVALID_STATE, "请在本机 TaskMind 桌面主窗口管理连接。")
        task = asyncio.current_task()
        if task and method in {
            "connections.start",
            "connections.bindQQ",
            "resources.recent",
            "resources.observe",
            "grants.create",
        }:
            socket.connector_requests.add(task)
        try:
            args = schema.model_validate(params)
            if schema is BindQQ:
                params.clear()
            return await _invoke(method, args, ctx, session)
        except ValidationError:
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "连接参数无效。") from None
        except (ConnectorError, GmailError) as exc:
            if schema is BindQQ:
                raise JsonRpcError(
                    INVALID_STATE,
                    "QQ 邮箱连接失败，请检查账号、授权码和 IMAP 服务后重试。",
                ) from None
            raise JsonRpcError(INVALID_STATE, str(exc)) from None
        except Exception as exc:
            # 第三方异常及参数可能含有个人数据，不进入通用 traceback 日志。
            logger.error("Connector %s failed (%s)", method, type(exc).__name__)
            raise JsonRpcError(
                INVALID_STATE, "连接操作失败，请检查来源后重试。"
            ) from None
        finally:
            if task:
                socket.connector_requests.discard(task)

    return handle


def register(dispatcher: RpcDispatcher) -> None:
    for method, schema in {
        "connections.list": Params,
        "connections.start": Connect,
        "connections.bindQQ": BindQQ,
        "connections.disconnect": ConfirmAccount,
        "resources.recent": ConfirmAccount,
        "resources.clear": Account,
        "resources.observe": Granted,
        "grants.create": Grant,
        "grants.revoke": Granted,
    }.items():
        dispatcher.register(method, _handler(method, schema))
