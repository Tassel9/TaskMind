"""Storage, notifications and allowed operations for one private workspace."""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.approval import ApprovalRequest, DesktopApprovalGate, SQLiteApprovalStore
from app.artifact import ArtifactService, SQLiteArtifactStore
from app.server.rpc import (
    JsonRpcError,
    RpcContext,
    RpcDispatcher,
    RpcErrorCode,
    RpcHub,
)
from app.server.rpc.dispatcher import Handler
from app.server.rpc.methods import approvals, artifacts, tasks
from app.task import FileTaskStore, Task, TaskStatus

from .database import postgres
from .objects import Objects
from .paths import check_database, private_directory


class GovernedWorkspace:
    """The authenticated server assigns root. RPC callers never supply a path."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.workspace_root = root / "files"
        database = root / "workspace.db"
        managed = root / "artifacts"
        plans = root / "tasks"
        if not root.is_absolute() or any(
            path.resolve() != path
            for path in (root, self.workspace_root, database, managed, plans)
        ):
            raise ValueError("workspace requires a private absolute directory")
        check_database(database)
        check_database(root / "devices.sqlite3")
        self.hub = RpcHub()
        accounts = root.parents[1] / "accounts.sqlite3"
        self.shared = postgres(accounts)
        if self.shared:
            self.artifact_store = self.artifact_service = Objects(accounts, root.name)
            return
        self.artifact_store = SQLiteArtifactStore(database)
        self.artifact_service = ArtifactService(
            self.artifact_store, self.workspace_root, managed_dir=managed
        )
        self.artifact_service.set_broadcaster(self.hub.broadcast)
        self.task_store = FileTaskStore(plans, artifacts=self.artifact_service)
        self.approval_store = SQLiteApprovalStore(database)
        self.desktop_approval_gate = DesktopApprovalGate(
            self.approval_store, broadcaster=self._approval_event
        )

    async def initialize(self) -> None:
        private_directory(self.root, exist_ok=True)
        if self.shared:
            return
        check_database(self.root / "workspace.db")
        self.workspace_root.mkdir(exist_ok=True)
        await self.artifact_store.initialize()
        await self.approval_store.initialize()
        await self.task_store.initialize()

        # Startup holds exclusive server ownership. A claimed task has no
        # surviving executor, even if the old process published before exiting.
        active = await self.task_store.list(status=TaskStatus.ACTIVE, limit=sys.maxsize)
        for task in active:
            if task.run_ids:
                delivered = await self._has_delivery(task)
                state = TaskStatus.COMPLETED if delivered else TaskStatus.FAILED
                await self.task_store.set_status(task.id, state)

    async def _has_delivery(self, task: Task) -> bool:
        """The writer publishes one file. Never replay a potentially billed run."""
        try:
            items = await self.artifact_store.list(
                run_id=task.run_ids[-1],
                conversation_id=task.owner_conversation_id,
                limit=2,
            )
            if len(items) != 1 or items[0].task_id != task.id:
                return False
            await asyncio.to_thread(self.artifact_service.read_managed, items[0])
        except (FileNotFoundError, NotADirectoryError, ValueError):
            return False
        return True

    async def close(self) -> None:
        """Stores close each transaction. The transport owns active sockets."""

    async def _approval_event(self, method: str, params: dict[str, Any]) -> None:
        await self.hub.broadcast(method, _approval_view(params))


def _approval_view(payload: dict[str, Any]) -> dict[str, Any]:
    """Host execution paths and local argument previews stay on the host."""

    def public(record: ApprovalRequest) -> ApprovalRequest:
        return record.model_copy(
            update={"arguments": {}, "execution_info": None, "reason": ""}
        )

    if "approvals" in payload:
        records = tuple(public(item) for item in payload["approvals"])
        return {"approvals": records, "count": len(records)}
    return {"approval": public(payload["approval"])}


class _NewTask(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=4000)
    conversation_id: str = Field(min_length=1, max_length=128)


async def _task_create(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    try:
        request = _NewTask.model_validate(params)
    except ValidationError:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "invalid task") from None
    task = await ctx.application.task_store.create(
        title=request.title,
        description=request.description,
        owner_conversation_id=request.conversation_id,
    )
    return {"task": task}


def _expose(handler: Handler, *fields: str, event: str | None = None) -> Handler:
    """Reject undeclared fields even if a desktop handler would ignore them."""

    async def call(params: dict[str, Any], ctx: RpcContext) -> Any:
        if params.keys() - fields:
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "unexpected parameter")
        if "task_id" in fields:
            key = params.get("task_id")
            if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
                raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "invalid task_id")
        for name in ("conversation_id", "run_id", "approval_id"):
            if name in params:
                value = params[name]
                if (
                    not isinstance(value, str)
                    or not value.strip()
                    or len(value) > 128
                    or not value.isprintable()
                    or "/" in value
                    or "\\" in value
                ):
                    raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, f"invalid {name}")
        if "limit" in params:
            limit = params["limit"]
            if type(limit) is not int or not 1 <= limit <= 200:
                raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "invalid limit")
        if params.get("scope", "once") != "once":
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "only once is supported")
        result = await handler(params, ctx)
        if event:
            await ctx.application.hub.broadcast(event, result)
        if "approval" in result or "approvals" in result:
            return _approval_view(result)
        return result

    return call


def build_workspace_dispatcher() -> RpcDispatcher:
    """Keep desktop-only operations out of the server's method registry."""
    dispatcher = RpcDispatcher()
    dispatcher.register_many(
        {
            "task.create": _expose(
                _task_create,
                "title",
                "description",
                "conversation_id",
                event="task.created",
            ),
            "task.list": _expose(tasks.task_list, "conversation_id", "limit"),
            "task.get": _expose(tasks.task_get, "task_id"),
            "task.plan_accept": _expose(
                tasks.task_plan_accept, "task_id", event="task.updated"
            ),
            "task.plan_reject": _expose(
                tasks.task_plan_reject, "task_id", event="task.updated"
            ),
            "approval.list": _expose(approvals.approval_list, "status", "limit"),
            "approval.get": _expose(approvals.approval_get, "approval_id"),
            "approval.approve": _expose(
                approvals.approval_approve, "approval_id", "scope"
            ),
            "approval.deny": _expose(approvals.approval_deny, "approval_id"),
            "artifact.list": _expose(
                artifacts.artifact_list, "conversation_id", "run_id", "limit"
            ),
            "artifact.get": _expose(artifacts.artifact_get, "id"),
        }
    )
    return dispatcher
