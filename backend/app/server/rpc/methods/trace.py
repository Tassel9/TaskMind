"""trace RPC methods：直接读现有 TraceStore，不另建第二套日志模型。"""

from __future__ import annotations

from typing import Any

from app.trace import summarize_run_usage
from app.trace.models import ExecutionBudget

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import COMPACT_OMIT, RESOURCE_NOT_FOUND, JsonRpcError, RpcErrorCode


async def trace_get(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "run_id is required")
    application = ctx.application
    trace = await application.trace_store.get(run_id)
    if trace is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "run trace not found")
    compact = getattr(ctx.connection, "compact_results", False)
    events = await application.trace_store.load_events(
        run_id, include_history=not compact,
    )
    usage = summarize_run_usage(events)
    if application.checkpoint_store is not None:
        ledger = application.checkpoint_store.model_requests
        totals = await ledger.snapshot_for_trace(run_id)
        if totals is not None:
            usage = usage.model_copy(update={
                "execution_budget": ExecutionBudget(
                    model_calls=totals.calls,
                    chargeable_tokens=totals.tokens,
                    unknown_requests=totals.unknown,
                )
            })
    return {
        "run": trace,
        "events": [
            event.model_dump(mode="json", exclude={"result": COMPACT_OMIT})
            if event.result else event
            for event in events
        ] if compact else events,
        "usage": usage,
    }


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("trace.get", trace_get)
