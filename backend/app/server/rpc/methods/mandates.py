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
from app.mandate.goals import Window
from app.mandate.resources import Budget
from app.mandate.timing import Review
from app.task.dependencies import TaskRef

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, JsonRpcError, RpcErrorCode
from .connectors import ID

logger = logging.getLogger(__name__)


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class CreateGoal(Params):
    confirmed: StrictBool
    grant_id: ID
    label: Annotated[str, Field(min_length=1, max_length=40)]
    timezone: Annotated[str, Field(min_length=1, max_length=80)]
    windows: Annotated[list[Window], Field(min_length=2, max_length=30)]
    budget: Budget | None = None


class UpdateGoal(Params):
    confirmed: StrictBool
    goal_id: ID
    action: Literal["handled", "stop"]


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
    budget: Budget | None = None


class Preview(Params):
    target: TaskRef


class CreateDelivery(Preview):
    confirmed: StrictBool
    allow_mark: StrictBool
    scope_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    approved_task_ids: Annotated[list[ID], Field(min_length=1, max_length=1000)]
    schedule: Schedule
    budget: Budget | None = None


class Open(Params):
    mandate_id: ID
    version: Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]


class Update(Open):
    confirmed: StrictBool
    action: Literal["handled", "stop", "reschedule", "revoke"]
    schedule: Schedule | None = None


class Ack(Params):
    notification_id: ID
    channel: Literal["foreground", "system"] | None = None


async def _invoke(method: str, args: Params, ctx: RpcContext) -> dict[str, Any]:
    service = ctx.application.mandates
    if isinstance(args, (CreateGoal, UpdateGoal)):
        if not args.confirmed:
            raise ConnectorError("请先确认持续委托操作。")
        if isinstance(args, CreateGoal):
            goal = await service.goals.create(
                args.grant_id, args.label, args.timezone, args.windows, args.budget
            )
        else:
            goal = await service.goals.update(args.goal_id, args.action)
        return {"goal": goal}
    if isinstance(args, (Create, Update, CreateDelivery)) and not args.confirmed:
        raise ConnectorError("请先确认跟进操作。")
    if isinstance(args, CreateDelivery):
        if not args.allow_mark:
            raise ConnectorError("请明确允许将受影响的交付标为待复核。")
        row = await service.require_reviews().create(
            args.target,
            args.scope_id,
            args.approved_task_ids,
            budget=args.budget,
            **args.schedule.resolve(1),
        )
        return {"mandate": row}
    if isinstance(args, Preview):
        return {"preview": await service.require_reviews().preview(args.target)}
    if isinstance(args, Create):
        row = await service.create(
            args.grant_id, budget=args.budget, **args.schedule.resolve(1)
        )
        return {"mandate": row}
    if isinstance(args, Update):
        if (args.action == "reschedule") != (args.schedule is not None):
            raise ConnectorError("只有改约时需要指定新时间。")
        values = args.schedule.resolve(args.version + 1) if args.schedule else {}
        row = await service.update(args.mandate_id, args.version, args.action, **values)
        return {"mandate": row}
    if isinstance(args, Open):
        return {"target": await service.open_target(args.mandate_id, args.version)}
    if isinstance(args, Ack):
        await service.ack(args.notification_id, args.channel)
        return {"ok": True}
    if method == "mandate.pull":
        return {"notifications": await service.pull()}
    if method == "mandate.resources":
        return await service.store.resources()
    if method == "mandate.opportunities":
        return {"opportunities": await service.opportunities()}
    snapshot = await service.goals.snapshot()
    if method == "mandate.goals":
        return {"goals": snapshot["goals"]}
    return {**snapshot, "delivery_enabled": bool(service.reviews)}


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
        "mandate.goals": Params,
        "mandate.createGoal": CreateGoal,
        "mandate.updateGoal": UpdateGoal,
        "mandate.resources": Params,
        "mandate.opportunities": Params,
        "mandate.create": Create,
        "mandate.previewDelivery": Preview,
        "mandate.createDelivery": CreateDelivery,
        "mandate.open": Open,
        "mandate.update": Update,
        "mandate.pull": Params,
        "mandate.ack": Ack,
    }.items():
        dispatcher.register(method, _handler(method, schema))
