"""Server-owned scheduled drafting, durable approval and one private publication."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from contextlib import suppress
from time import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.server.rpc import INVALID_STATE, JsonRpcError, RpcContext, RpcErrorCode

from . import devices
from .journal import Journal, digest


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Events(_Args):
    after: int = Field(default=0, ge=0, lt=2**63)
    limit: int = Field(default=100, ge=1, le=200)


class _Id(_Args):
    job_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class _Submit(_Args):
    request_key: str = Field(pattern=r"^[a-zA-Z0-9._-]{8,128}$")
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=4000)
    run_at: int | None = Field(default=None, ge=0, le=253402300799)
    filename: str | None = Field(default=None, min_length=1, max_length=128)
    content: str | None = None
    grant_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,128}$")


class _Decision(_Id):
    request_key: str = Field(pattern=r"^[a-zA-Z0-9._-]{8,128}$")
    decision: Literal["approve", "deny"]


def _validate(model, params):
    try:
        obj = model.model_validate(params)
        if isinstance(obj, _Submit):
            if (
                not obj.title.strip()
                or (obj.filename is None) != (obj.content is None)
                or (
                    obj.filename
                    and (
                        obj.grant_id
                        or not obj.filename.isprintable()
                        or "/" in obj.filename
                        or "\\" in obj.filename
                        or len(obj.content.encode()) > 8192
                        or "\x00" in obj.content
                    )
                )
            ):
                raise ValueError
        return obj.model_dump(exclude_none=True)
    except (ValidationError, ValueError):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS, "invalid job parameters"
        ) from None


def _view(job):
    return {
        k: v
        for k, v in job.items()
        if k
        not in {
            "content",
            "user_id",
            "workspace_id",
            "decided_by",
            "draft_digest",
            "input_digest",
        }
    }


class Jobs:
    def __init__(self, path, store, spaces, agent, release_lock):
        self.release_lock = release_lock
        self.db = Journal(path)
        self.store = store
        self.spaces = spaces
        self.agent = agent
        self.wake = asyncio.Event()
        self.closing = False
        self.locks = defaultdict(asyncio.Lock)
        self.work = {}
        self.loop = None
        self.cursor = defaultdict(int)
        self.last_space = ""
        self.last_actor = defaultdict(str)

    async def start(self):
        await asyncio.to_thread(self.db.recover, self.cluster.external)
        self.closing = False
        self.loop = asyncio.create_task(self._poll())

    async def close(self):
        self.closing = True
        self.wake.set()
        await self.loop
        await asyncio.gather(*self.work.values(), return_exceptions=True)

    def register(self, dispatcher):
        for method, model in (
            ("job.submit", _Submit),
            ("job.list", _Args),
            ("job.events", _Events),
            ("job.get", _Id),
            ("job.cancel", _Id),
            ("job.decide", _Decision),
            ("job.audit", _Id),
        ):

            async def handle(params, ctx, method=method, model=model):
                return await self.rpc(method, _validate(model, params), ctx)

            dispatcher.register(method, handle)

    async def rpc(self, method, data, ctx: RpcContext):
        owner = ctx.principal
        if not owner or ctx.request_id is None:
            raise JsonRpcError(INVALID_STATE, "authenticated request required")
        if method == "job.events":
            return await asyncio.to_thread(self.db.events, owner, **data)
        if method == "job.list":
            listed = await asyncio.to_thread(self.db.list, owner)
            if self.cluster.external:
                for entry in listed:
                    entry["worker_managed"] = True
            return {"jobs": listed}
        if method == "job.audit":
            return await asyncio.to_thread(self.db.audit, owner, data["job_id"])
        if method == "job.get":
            job = await asyncio.to_thread(self.db.get, owner, data["job_id"])
        else:
            async with self.locks[owner.workspace_id]:
                if not await ctx.connection.session.active():
                    raise JsonRpcError(INVALID_STATE, "session expired")
                if self.agent.profile_unavailable and method in (
                    "job.submit",
                    "job.decide",
                ):
                    raise JsonRpcError(
                        INVALID_STATE, "published model configuration unavailable"
                    )
                job = await asyncio.to_thread(
                    self.db.request,
                    owner,
                    method,
                    data,
                    self.agent.version,
                    workspace_root=ctx.application.root,
                )
                if job["status"] == "reserving":
                    job = await self._reserve(ctx.application, job)
                if job["status"] == "publishing":
                    job = await self._publish(ctx.application, job)
                self.wake.set()
                await self._notify(ctx.application, job)
        view = _view(job)
        if owner.role != "private":
            view["user_id"] = job["user_id"]
        if self.cluster.external:
            view["worker_managed"] = True
        return {"job": view}

    async def notify_worker(self, job_id):
        job = await asyncio.to_thread(self.db.notice, job_id)
        if job:
            space = self.spaces.current(job["workspace_id"])
            if space:
                await self._notify(space, job)

    async def _notify(self, space, job):
        await space.hub.broadcast(
            "job.updated", {"id": job["id"], "status": job["status"]}
        )

    async def _change(self, job, status, **fields):
        return await asyncio.to_thread(self.db.change, job, status, **fields)

    async def _owner(self, job):
        return await asyncio.to_thread(
            self.store.execution_owner, job["user_id"], job["workspace_id"], job["id"]
        )

    async def _reserve(self, space, job):
        try:
            await devices.reserve_input(
                space, job["grant_id"], job["id"], job["run_at"] + 3600
            )
        except ValueError:
            return await self._change(job, "failed", error="设备授权不可用")
        return await self._change(job, "queued")

    async def _poll(self):
        while not self.closing:
            self.wake.clear()
            try:
                if self.cluster.external and not self.agent.profile_unavailable:
                    await asyncio.to_thread(self.cluster.recover, self.agent.version)
                rows = (
                    []
                    if self.agent.profile_unavailable
                    else await asyncio.to_thread(self.db.due, self.agent.version)
                )
                # A device that stays offline cannot block a different grant.
                waits = defaultdict(list)
                ready = []
                for job in rows:
                    if job["status"] == "waiting_device":
                        waits[job["workspace_id"]].append(job)
                    else:
                        ready.append(job)
                for key, waiting in waits.items():
                    ready.append(waiting[self.cursor[key] % len(waiting)])
                # At most one slot per workspace. Rotate across workspaces as
                # well, even when all four slots keep observing offline devices.
                by_actor = defaultdict(dict)
                for job in ready:
                    by_actor[job["workspace_id"]].setdefault(job["user_id"], job)
                choices = {}
                for key, actors in by_actor.items():
                    actor = min(
                        actors, key=lambda uid: (uid <= self.last_actor[key], uid)
                    )
                    choices[key] = actors[actor]
                for key in sorted(choices, key=lambda k: (k <= self.last_space, k)):
                    job = choices[key]
                    if self.closing or len(self.work) >= 4:
                        break
                    if key in self.work:
                        continue
                    if job["status"] == "waiting_device":
                        self.cursor[key] += 1
                    self.last_space = key
                    self.last_actor[key] = job["user_id"]
                    self.work[key] = asyncio.create_task(self._process(job))
            except Exception:
                logging.getLogger(__name__).error("Server job queue unavailable")
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self.wake.wait(), timeout=0.3 if self.cluster.external else 1
                )

    async def _process(self, job):
        key = job["workspace_id"]
        try:
            owner = await self._owner(job)
            if not owner:
                await self._change(job, "cancelled", error="账号已停用")
                return
            space = await self.spaces.get(owner)
            async with self.locks[key]:
                current = await asyncio.to_thread(self.db.get, owner, job["id"])
                if (
                    current["status"] != job["status"]
                    or current["user_id"] != job["user_id"]
                ):
                    return
                job = current
                state = job["status"]
                if state == "publishing":
                    final = await self._publish(space, job)
                elif state == "pending" or job["version"] != self.agent.version:
                    if job["grant_id"] and state in (
                        "queued",
                        "waiting_device",
                        "reserving",
                    ):
                        await devices.cancel_input(space, job["grant_id"], job["id"])
                    final = await self._change(
                        job, "expired", error="审批已过期或配置已变更"
                    )
                elif state == "reserving":
                    final = await self._reserve(space, job)
                else:
                    final = await self._claim(space, job)
                if final["status"] != state:
                    await self._notify(space, final)
            if final["status"] == "running":
                await self._execute(space, final)
        except JsonRpcError:
            # Cancellation or another decision won a compare-and-set.
            pass
        except Exception:
            logging.getLogger(__name__).error("Job transition failed for %s", job["id"])
        finally:
            self.work.pop(key, None)

    async def _claim(self, space, job):
        content = job["content"]
        if job["grant_id"]:
            try:
                content = await devices.request_input(
                    space, job["grant_id"], job["id"], job["run_at"] + 3600
                )
            except ValueError:
                return await self._change(
                    job, "failed", error="设备拒绝、已过期或文件已变化"
                )
            if content is None:
                if job["status"] == "waiting_device":
                    return job
                return await self._change(job, "waiting_device")
        elif content is not None and digest(content) != job["input_digest"]:
            return await self._change(job, "failed", error="输入校验失败")
        return await self._change(
            job,
            "ready" if self.cluster.external else "running",
            content=content,
            input_digest=digest(content) if content is not None else None,
        )

    async def _execute(self, space, job):
        prompt = f"{job['title']}\n{job['description']}"
        if job["content"] is not None:
            prompt += f"\n\n附件内容\n{job['content']}"
        if not await self._owner(job) or self.agent.version != job["version"]:
            await self._change(job, "cancelled", error="执行授权已失效")
            return
        try:
            draft, tokens = await self.agent.write(prompt, job["id"], job["id"])
        except Exception:
            job = await self._change(
                job, "failed", error="模型执行失败，请核对服务配置"
            )
        else:
            async with self.release_lock:
                if not await self._owner(job):
                    job = await self._change(
                        job, "cancelled", tokens=tokens, error="账号已停用"
                    )
                elif self.agent.version != job["version"]:
                    job = await self._change(
                        job, "expired", tokens=tokens, error="版本已变更"
                    )
                else:
                    job = await self._change(
                        job,
                        "pending",
                        draft=draft,
                        draft_digest=digest(draft),
                        tokens=tokens,
                        expires_at=int(time()) + 86400,
                    )
        await self._notify(space, job)

    async def _publish(self, space, job):
        async with self.release_lock:
            return await self._deliver(space, job)

    async def _deliver(self, space, job):
        # Reconcile the immutable operation receipt before any new side effect.
        operation = "job-" + job["id"]
        existing = await space.artifact_store.get_by_operation(operation)
        if not existing:
            if (
                job["expires_at"] <= time()
                or self.agent.version != job["version"]
                or not await self._owner(job)
                or not await asyncio.to_thread(
                    self.store.approval_active,
                    job["decided_by"],
                    job["workspace_id"],
                    job["id"],
                )
            ):
                return await self._change(job, "expired", error="发布授权已失效")
            content = job["draft"].encode()
            if digest(job["draft"]) != job["draft_digest"]:
                return await self._change(job, "review", error="草稿内容已变化")
            if getattr(space, "shared", False):
                existing = await space.artifact_service.publish(job, content)
            else:
                name = job["id"] + ".txt"
                path = space.workspace_root / name
                if path.exists():
                    if path.resolve() != path or path.read_bytes() != content:
                        return await self._change(job, "review", error="交付内容待核对")
                else:
                    with path.open("xb") as stream:
                        stream.write(content)
                try:
                    existing = await space.artifact_service.publish_file(
                        path=name,
                        title=job["title"],
                        conversation_id=job["id"],
                        run_id=job["id"],
                        task_id=job["id"],
                        operation_id=operation,
                    )
                except Exception:
                    existing = await space.artifact_store.get_by_operation(operation)
                    if not existing:
                        return await self._change(job, "review", error="请核对发布结果")
        try:
            if (
                existing.task_id != job["id"]
                or existing.run_id != job["id"]
                or existing.conversation_id != job["id"]
                or existing.sha256 != job["draft_digest"]
            ):
                raise ValueError
            await asyncio.to_thread(space.artifact_service.read_managed, existing)
        except (OSError, ValueError):
            return await self._change(job, "review", error="交付回执不一致")
        return await self._change(job, "completed", artifact_id=existing.id)
