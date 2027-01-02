"""conversation RPC methods。

conversation.send 必须继续走 ``ConversationService.dispatch``（统一
load → Run → 写回），RPC 层禁止自己复制执行链。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from typing import Any, Literal
from uuid import UUID
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field

from app.agent.collaboration import team_request
from app.agent.profile_context import (
    mixed_profile_task,
    profile_request,
    requested_fields,
)
from app.application import title_from_content
from app.conversation import ConversationSource, TriggerContext
from app.conversation.inbox import Send
from app.conversation.inputs import InboxItem
from app.conversation.store import ConversationChanged
from app.memory.preferences.service import (
    DuplicateInput,
    PreferenceTurn,
    preference_request,
)
from app.memory.preferences.store import PreferenceError
from app.memory.profile import ProfileError
from app.models.selection import ModelSelection, select_model
from app.models.types import AgentMode
from app.verification import DeliveryRequirement

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import INVALID_STATE, RESOURCE_NOT_FOUND, JsonRpcError, RpcErrorCode
from .model_settings import chat_selection
from .profile import _session, require_profile_desktop

# Dispatch already serializes a single conversation. A resend can land in
# another conversation, so serialize only matching authenticated V5 inputs
# around that existing dispatch. Owners and waiters hold the only strong refs.
_deliveries: WeakValueDictionary[
    tuple[asyncio.AbstractEventLoop, str, str], asyncio.Lock
] = WeakValueDictionary()


@asynccontextmanager
async def _one_delivery(turn: PreferenceTurn) -> AsyncIterator[None]:
    try:
        owner = turn.service.store.partition
    except PreferenceError:
        # Preserve ordinary chat when local personalization is unavailable.
        yield
        return
    key = (asyncio.get_running_loop(), owner, turn.input_id)
    async with _deliveries.setdefault(key, asyncio.Lock()):
        if not turn.connected():
            raise JsonRpcError(INVALID_STATE, "桌面连接已变更，请重试。")
        yield


async def conversation_list(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    limit = _positive_int(params, "limit", default=50)
    conversations = await ctx.application.conversation_store.list(limit=limit)
    return {"conversations": conversations, "count": len(conversations)}


async def conversation_get(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    conversation_id = _require_str(params, "conversation_id")
    application = ctx.application
    chats = application.conversation_store
    page = {}
    if "page_size" in params:
        size = _positive_int(params, "page_size", default=64)
        before = params.get("before")
        revision = params.get("revision")
        has_cursor = "before" in params or "revision" in params
        valid_cursor = (
            type(before) is int and 0 < before < 2**63
            and isinstance(revision, str) and 0 < len(revision) <= 20
            and revision.isascii() and revision.isdigit()
        )
        if size > 128 or (has_cursor and not valid_cursor):
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "invalid history page")
    elif "before" in params or "revision" in params:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "page_size is required")
    store = getattr(application, "preference_store", None)
    session = _session(ctx) if store else None
    owner = None
    if store and session:
        try:
            snapshot = await store.snapshot()
            if snapshot["enabled"]:
                owner = store.partition
        except PreferenceError:
            pass
    if "page_size" in params:
        try:
            conversation, messages, data, reply = await chats.display_page(
                conversation_id, size=size, before=before, revision=revision,
                owner=owner,
            )
        except KeyError as exc:
            raise JsonRpcError(RESOURCE_NOT_FOUND, "conversation not found") from exc
        except ConversationChanged as exc:
            raise JsonRpcError(INVALID_STATE, str(exc)) from exc
        page = {"page": data}
    else:
        conversation = await chats.get(conversation_id)
        if conversation is None:
            raise JsonRpcError(RESOURCE_NOT_FOUND, "conversation not found")
        messages, reply = await chats.load_with_reply(conversation_id, owner)
    result = {"conversation": conversation, "messages": messages, **page}
    if owner and reply and _session(ctx) == session:
        usage = []
        if reply["usage_refs"] and snapshot["auto_apply"]:
            try:
                latest = await store.snapshot()
                refs = json.loads(reply["usage_refs"])
                if latest["auto_apply"] and isinstance(refs, dict):
                    usage = [
                        {key: row[key] for key in (
                            "id", "scope", "field", "value", "support",
                        )} | {"revision": latest["revision"]}
                        for row in latest["items"]
                        if row["source"] == "inferred" and not row["auto_paused"]
                        and row["state"] == "active"
                        and refs.get(row["id"]) == row["revision"]
                    ]
            except (PreferenceError, ValueError):
                pass
        if _session(ctx) != session:
            return result
        return {
            **result,
            "preference_result_id": reply["result_id"],
            **({"preference_usage": usage} if usage else {}),
        }
    return result


async def conversation_create(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    title = params.get("title")
    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "title must be a string")
    conversation = await ctx.application.conversation_store.create(
        title=title or "新会话"
    )
    return {"conversation": conversation}


async def conversation_send(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    conversation_id = _require_str(params, "conversation_id")
    content = _require_str(params, "content")
    if not content.strip():
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "content must be non-empty")
    selection = chat_selection(params.get("model_selection"), ctx)

    # 可选执行模式：normal（默认）/ plan。
    mode = AgentMode.NORMAL
    raw_mode = params.get("mode")
    if raw_mode is not None:
        try:
            mode = AgentMode(raw_mode)
        except ValueError as exc:
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS,
                f"invalid mode: {raw_mode}",
            ) from exc

    application = ctx.application
    conversation = await application.conversation_store.get(conversation_id)
    if conversation is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "conversation not found")

    # 统一执行入口：禁止 RPC 层自己 load history → start → save。
    delivery = None
    if params.get("delivery_requirement") is not None:
        try:
            delivery = DeliveryRequirement.model_validate(
                params["delivery_requirement"], strict=True
            )
        except (TypeError, ValueError) as exc:
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS, "invalid delivery_requirement"
            ) from exc
    scope = nullcontext()
    turn = None
    skip = params.get("skip_preference_once", False)
    if type(skip) is not bool:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "无效的单次偏好设置。")
    v5 = getattr(getattr(application, "preference_store", None), "v5", False)
    if (
        mode == AgentMode.NORMAL
        and not delivery
        and getattr(ctx.connection, "desktop_session", None)
        and (requested := requested_fields(content, v5=v5))
    ):
        session = require_profile_desktop(ctx)
        store = getattr(application, "profile_store", None)
        if store is not None:
            try:
                _, saved = await store.list_fields()
            except ProfileError:
                raise JsonRpcError(INVALID_STATE, "无法核对本机个人资料。") from None
            if session != require_profile_desktop(ctx):
                raise JsonRpcError(INVALID_STATE, "桌面连接已变更，请重试。")
            selected = tuple(k for k in requested if k in saved)
            scope = profile_request(
                selected, conversation_id, requested=requested if v5 else None
            )
    elif (
        mode == AgentMode.NORMAL
        and not delivery
        and not skip
        and not mixed_profile_task(content)
        and params.get("input_id")
        and (preferences := getattr(application, "preferences", None))
        and (session := _session(ctx))
    ):
        reply_to = params.get("reply_to_result_id")
        try:
            input_id = UUID(params["input_id"]).hex
            if reply_to is not None and (
                not isinstance(reply_to, str) or len(reply_to) > 128
            ):
                raise ValueError
        except (ValueError, AttributeError, TypeError):
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS, "无效的聊天输入标识。"
            ) from None
        turn = PreferenceTurn(
            preferences,
            conversation_id,
            input_id,
            reply_to,
            connected=lambda: _session(ctx) == session,
        )
        scope = preference_request(turn)
    worker = (
        getattr(application, "subagent_supervisor", None)
        if mode is AgentMode.NORMAL and not delivery and _session(ctx)
        and not mixed_profile_task(content)
        else None
    )
    try:
        gate = _one_delivery(turn) if v5 and turn else nullcontext()
        async with gate:
            with (
                scope,
                team_request(conversation_id, content, worker),
                select_model(selection),
            ):
                dispatch = await application.conversation_service.dispatch(
                    conversation_id=conversation_id,
                    content=content,
                    trigger=TriggerContext(source=ConversationSource.MANUAL),
                    mode=mode,
                    **({"delivery_requirement": delivery} if delivery else {}),
                )
    except ConversationChanged as exc:
        raise JsonRpcError(INVALID_STATE, str(exc)) from exc
    except DuplicateInput:
        raise JsonRpcError(
            INVALID_STATE, "本次输入已处理，请刷新会话查看结果。"
        ) from None
    # 新会话第一次手动发送 → 复用现有标题生成逻辑。
    if conversation.title == "新会话" and not conversation.message_count:
        await application.conversation_store.rename(
            conversation_id,
            title_from_content(content),
        )
    return {
        "conversation_id": conversation_id,
        "run": dispatch.run,
        "result": dispatch.result,
        "content": dispatch.result.content,
        **(
            {
                "preference_result_id": turn.result_id,
                "preference_decision": turn.decision,
            }
            if turn and turn.connected()
            else {}
        ),
        # Plan Mode：本轮创建 / 更新的 PENDING Task ID（normal 为 null）。
        "plan_task_id": dispatch.result.plan_task_id,
    }


class _InboxCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    conversation_id: str = Field(min_length=1, max_length=512)
    action: Literal["list", "enqueue", "edit", "remove", "steer", "steer_all", "resume"]
    item_id: str | None = None
    run_id: str | None = Field(default=None, min_length=1, max_length=512)
    delivery: Literal["steer", "followup"] = "followup"
    mode: Literal["normal", "plan"] = "normal"
    content: str | None = None
    delivery_requirement: DeliveryRequirement | None = None
    skip_preference_once: bool = False
    model_selection: ModelSelection | None = None

    def item(self) -> InboxItem | None:
        if self.action in ("enqueue", "edit", "remove", "steer"):
            if not self.item_id or self.item_id not in (
                UUID(self.item_id).hex, str(UUID(self.item_id)),
            ):
                raise ValueError
        if self.action in ("enqueue", "edit") and not (self.content or "").strip():
            raise ValueError
        if self.delivery_requirement and (
            self.delivery == "steer" or self.action != "enqueue"
        ):
            raise ValueError
        if self.action != "enqueue":
            return None
        assert self.item_id and self.content
        return InboxItem(
            id=self.item_id, content=self.content, mode=AgentMode(self.mode),
            delivery_requirement=self.delivery_requirement,
            skip_preference_once=self.skip_preference_once,
            model_selection=self.model_selection,
        )


def queued_sender(cid: str, ctx: RpcContext) -> Send:
    async def send(row: InboxItem) -> None:
        # Re-enter ordinary dispatch after the previous transcript is saved.
        # No reply_to_result_id: the queued author had not seen that result.
        await conversation_send({
            "conversation_id": cid, "input_id": row.id,
            **row.model_dump(mode="json", exclude={"id"}, exclude_none=True),
        }, ctx)

    return send


async def conversation_inbox(
    params: dict[str, Any], ctx: RpcContext,
) -> dict[str, Any]:
    if not _session(ctx):
        raise JsonRpcError(INVALID_STATE, "请在本机桌面主窗口管理对话队列。")
    try:
        cmd = _InboxCommand.model_validate(params)
        item = cmd.item()
        if cmd.model_selection:
            if item is None:
                raise ValueError
            chat_selection(cmd.model_selection, ctx)
    except ValueError:
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS, "请检查消息、发送方式和交付要求。"
        ) from None
    app = ctx.application
    cid = cmd.conversation_id
    if not await app.conversation_store.get(cid):
        raise JsonRpcError(RESOURCE_NOT_FOUND, "找不到该会话。")
    if cmd.run_id:
        run = await app.run_manager.get_run(cmd.run_id)
        if run is None or run.conversation_id != cid:
            raise JsonRpcError(INVALID_STATE, "本次运行与当前会话不匹配。")

    box = app.conversation_service.inboxes.get(cid)
    command = asyncio.create_task(box.command(
        cmd.action, queued_sender(cid, ctx), item=item, item_id=cmd.item_id,
        content=cmd.content,
        run_id=cmd.run_id, steer=cmd.delivery == "steer",
    ))
    try:
        return await asyncio.shield(command)
    except asyncio.CancelledError:
        await asyncio.gather(command, return_exceptions=True)
        raise
    except ValueError as exc:
        raise JsonRpcError(INVALID_STATE, str(exc)) from None


async def conversation_rename(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    conversation_id = _require_str(params, "conversation_id")
    title = _require_str(params, "title")
    try:
        conversation = await ctx.application.conversation_store.rename(
            conversation_id, title
        )
    except KeyError as exc:
        raise JsonRpcError(RESOURCE_NOT_FOUND, str(exc)) from exc
    return {"conversation": conversation}


async def conversation_delete(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    conversation_id = _require_str(params, "conversation_id")
    lifecycle = ctx.application.conversation_lifecycle
    if lifecycle is None:  # pragma: no cover - Application.start() 装配保证
        raise RuntimeError("conversation lifecycle unavailable")
    result = await lifecycle.delete(conversation_id)
    if result is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "conversation not found")
    ctx.application.conversation_service.inboxes.forget(conversation_id)
    return result.model_dump(mode="json")


def _require_str(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, f"{key} is required")
    return value


def _positive_int(params: dict[str, Any], key: str, *, default: int) -> int:
    value = params.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            f"{key} must be a positive integer",
        )
    return value


async def compact_results(params: dict[str, Any], ctx: RpcContext) -> None:
    """The desktop opts in once per connection. Legacy clients keep full results."""
    if params:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "no parameters expected")
    ctx.connection.compact_results = True


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("client.compactResults", compact_results)
    dispatcher.register("conversation.list", conversation_list)
    dispatcher.register("conversation.get", conversation_get)
    dispatcher.register("conversation.create", conversation_create)
    dispatcher.register("conversation.send", conversation_send)
    dispatcher.register("conversation.inbox", conversation_inbox)
    dispatcher.register("conversation.rename", conversation_rename)
    dispatcher.register("conversation.delete", conversation_delete)
