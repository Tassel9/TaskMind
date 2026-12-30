"""明确授权的本机跟进。查证与领提醒都不通过普通会话广播。"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
)

from app.connectors.store import ConnectorError
from app.mandate.timing import Review

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, JsonRpcError, RpcErrorCode
from .connectors import ID

logger = logging.getLogger(__name__)


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Schedule(Params):
    timezone: Annotated[str, Field(min_length=1, max_length=80)]
    until: AwareDatetime
    due_at: AwareDatetime | None = None
    review: Review | None = None

    def resolve(self, version: int) -> dict[str, Any]:
        due, until, timing = self.due_at, self.until, None
        if self.review is not None:
            if due is not None:
                raise ConnectorError("固定时间与评审倒推只能选一种。")
            due, timing = self.review.calculate()
            if due is None:
                raise ConnectorError("旁听者只需检查日程冲突，无须安排材料跟进。")
            timing["revision"] = version
            until = min(until, datetime.fromisoformat(timing["decision_at"]))
        if due is None:
            raise ConnectorError("请指定跟进时间。")
        return dict(due_at=due, until=until, timezone=self.timezone, timing=timing)


class Create(Params):
    confirmed: StrictBool
    grant_id: ID
    schedule: Schedule


class Update(Params):
    confirmed: StrictBool
    mandate_id: ID
    version: Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
    action: Literal["handled", "stop", "reschedule"]
    schedule: Schedule | None = None


class Ack(Params):
    notification_id: ID


async def _invoke(method: str, args: Params, ctx: RpcContext) -> dict[str, Any]:
    service = ctx.application.mandates
    if isinstance(args, (Create, Update)) and not args.confirmed:
        raise ConnectorError("请先确认跟进操作。")
    if isinstance(args, Create):
        row = await service.create(args.grant_id, **args.schedule.resolve(1))
        return {"mandate": row}
    if isinstance(args, Update):
        if (args.action == "reschedule") != (args.schedule is not None):
            raise ConnectorError("只有改约时需要指定新时间。")
        values = args.schedule.resolve(args.version + 1) if args.schedule else {}
        row = await service.update(
            args.mandate_id, args.version, args.action, **values
        )
        return {"mandate": row}
    if isinstance(args, Ack):
        await service.ack(args.notification_id)
        return {"ok": True}
    if method == "mandate.pull":
        return {"notifications": await service.pull()}
    if method == "mandate.opportunities":
        return {"opportunities": await service.opportunities()}
    return {"mandates": await service.list()}


def _handler(method: str, schema: type[Params]):
    async def handle(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
        socket = ctx.connection
        if not getattr(socket, "desktop_session", None) or getattr(
            socket, "is_closed", True
        ):
            raise JsonRpcError(INVALID_STATE, "请在本机桌面主窗口管理跟进。")
        try:
            return await _invoke(method, schema.model_validate(params), ctx)
        except ValidationError:
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS, "请检查跟进对象、时间与版本。"
            ) from None
        except ConnectorError as exc:
            raise JsonRpcError(INVALID_STATE, str(exc)) from None
        except Exception as exc:
            logger.error("Mandate %s failed (%s)", method, type(exc).__name__)
            raise JsonRpcError(INVALID_STATE, "跟进操作失败，请刷新。") from None

    return handle


def register(dispatcher: RpcDispatcher) -> None:
    for method, schema in {
        "mandate.list": Params,
        "mandate.opportunities": Params,
        "mandate.create": Create,
        "mandate.update": Update,
        "mandate.pull": Params,
        "mandate.ack": Ack,
    }.items():
        dispatcher.register(method, _handler(method, schema))
