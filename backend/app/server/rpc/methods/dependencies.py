"""桌面确认后授权单一验收版本，不注册为模型工具。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from app.task.dependencies import TaskRef

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, RESOURCE_NOT_FOUND, JsonRpcError, RpcErrorCode


class Confirm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmed: StrictBool


class Grant(Confirm):
    producer: TaskRef
    consumer: TaskRef


class Revoke(Confirm):
    consumer: TaskRef
    grant_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Review(Confirm):
    target: TaskRef


class Revise(Review):
    publish: StrictBool
    expected_input_version: str | None = Field(default=None, max_length=128)
    exact_content: str | None = Field(default=None, max_length=100_000)
    path: str | None = Field(default=None, max_length=1024)


def _handler(schema: type[Confirm]):
    async def invoke(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
        if not ctx.connection.desktop_session or ctx.connection.is_closed:
            raise JsonRpcError(INVALID_STATE, "请在本机桌面窗口管理任务授权")
        service = ctx.application.task_store.dependencies
        try:
            args = schema.model_validate(params)
            if not args.confirmed:
                raise JsonRpcError(INVALID_STATE, "请先确认本次操作")
            if isinstance(args, Grant):
                task = await service.grant(args.producer, args.consumer)
            elif isinstance(args, Revoke):
                task = await service.revoke(args.consumer, args.grant_id)
            elif isinstance(args, Revise):
                task = await service.revise(
                    args.target,
                    publish=args.publish,
                    path=args.path,
                    exact_content=args.exact_content,
                    expected_input_version=args.expected_input_version,
                )
            elif isinstance(args, Review):
                task, observed = await service.review(args.target)
                return {"task": task, "observed_input_version": observed}
            else:
                raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "不支持此操作")
        except ValidationError:
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "任务参数无效") from None
        except KeyError:
            raise JsonRpcError(RESOURCE_NOT_FOUND, "任务或授权不存在") from None
        except ValueError as exc:
            raise JsonRpcError(INVALID_STATE, str(exc)) from None
        return {"task": task}

    return invoke


def register(dispatcher: RpcDispatcher) -> None:
    for method, schema in {
        "grant": Grant,
        "revoke": Revoke,
        "review": Review,
        "revise": Revise,
    }.items():
        dispatcher.register(f"task.dependencies.{method}", _handler(schema))
