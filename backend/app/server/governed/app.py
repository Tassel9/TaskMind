"""Independent authenticated HTTP and JSON-RPC entry point for TaskMind Server."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections import OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import asdict
from pathlib import Path
from time import monotonic
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers

from app.models.registry import ModelAdapterRegistry
from app.run.ownership import DatabaseOwner
from app.server.rpc import (
    INVALID_STATE,
    JsonRpcError,
    RpcConnection,
    RpcContext,
    parse_message,
)

from . import devices, teams, writer_memory
from .agent import ServerAgent
from .cluster import Cluster
from .database import connect, deployment, postgres
from .identity import AuthenticationError, IdentityStore, Principal
from .jobs import Jobs
from .paths import check_database, local_path
from .releases import Releases
from .session import ServerSession
from .workspace import GovernedWorkspace, build_workspace_dispatcher

_HEX_ID = re.compile("[a-f0-9]{32}")
_MAX_DOWNLOAD = 8 * 1024 * 1024


class _Workspaces:
    """One storage handle and one broadcast hub per server-issued workspace."""

    def __init__(self, root: Path):
        self._root = root
        self._spaces: dict[str, GovernedWorkspace] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.stack = AsyncExitStack()

    def current(self, workspace_id):
        return self._spaces.get(workspace_id)

    async def get(self, principal: Principal) -> GovernedWorkspace:
        key = principal.workspace_id
        path = self._root / "spaces" / key
        if not _HEX_ID.fullmatch(key) or path.resolve() != path:
            raise RuntimeError("Invalid server workspace")
        async with self._locks.setdefault(key, asyncio.Lock()):
            if key not in self._spaces:
                workspace = GovernedWorkspace(path)
                try:
                    await workspace.initialize()
                except BaseException:
                    await workspace.close()
                    raise
                self.stack.push_async_callback(workspace.close)
                self._spaces[key] = workspace
            return self._spaces[key]


class _HttpPeer:
    desktop_session = None
    is_closed = False

    def __init__(self, session: ServerSession, space: GovernedWorkspace):
        self.session = session
        self.hub = space.hub


class _LoginLimit:
    """Bound work for distinct names as well as per-account login attempts."""

    def __init__(self) -> None:
        self.slots = asyncio.Semaphore(4)
        self.sources: OrderedDict[str, tuple[float, int]] = OrderedDict()

    def check(self, request: Request) -> None:
        host = request.client.host if request.client else ""
        now = monotonic()
        start, count = self.sources.pop(host, (now, 0))
        if now - start >= 60:
            start, count = now, 0
        self.sources[host] = start, count + 1
        if len(self.sources) > 4096:
            self.sources.popitem(last=False)
        if count >= 60 or self.slots.locked():
            raise HTTPException(429, "Too many login requests")


async def _credentials(request: Request) -> tuple[str, str]:
    # Avoid validation responses that echo the supplied password.
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        raise HTTPException(415, "Expected application/json")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16384:
            raise HTTPException(413, "Request too large")
        body.extend(chunk)
    try:
        data = json.loads(body)
        if isinstance(data, dict) and set(data) == {"username", "password"}:
            username, password = data["username"], data["password"]
            if isinstance(username, str) and isinstance(password, str):
                password.encode("utf8")
                return username, password
    except (ValueError, RecursionError):
        pass
    raise HTTPException(400, "Invalid login request")


async def _session(headers: Headers, store: IdentityStore) -> ServerSession:
    values = headers.getlist("authorization")
    if len(values) != 1:
        raise AuthenticationError
    scheme, _, token = values[0].partition(" ")
    if scheme.lower() != "bearer":
        raise AuthenticationError
    scopes = headers.getlist("x-taskmind-workspace")
    if len(scopes) > 1 or (scopes and not _HEX_ID.fullmatch(scopes[0])):
        raise AuthenticationError
    principal = await asyncio.to_thread(
        store.authenticate, token, scopes[0] if scopes else None
    )
    return ServerSession(store, principal, token)


async def _check_http_session(
    session: ServerSession, *, transferred: bool = False
) -> None:
    if await session.active() or transferred:
        return
    # An old team request must not clear the login shared by other workspaces.
    # Recheck the login only to classify the rejection, never to release data.
    actor = session.principal
    if actor.role != "private" and not actor.is_service:
        try:
            current = await asyncio.to_thread(session.store.authenticate, session.token)
        except sqlite3.Error:
            raise AuthenticationError from None
        if current.user_id == actor.user_id:
            raise teams.WorkspaceDenied
    raise AuthenticationError


def create_server(
    root: Path,
    *,
    provider: str | None = None,
    external_workers: bool = False,
    registry: ModelAdapterRegistry | None = None,
) -> FastAPI:
    root = local_path(root)
    accounts = root / "accounts.sqlite3"
    store = IdentityStore(accounts)
    owner = DatabaseOwner(accounts)
    spaces = _Workspaces(root)
    login_limit = _LoginLimit()
    agent = ServerAgent(provider, registry)
    dispatcher = build_workspace_dispatcher()
    shared = postgres(accounts)

    def authorize(user, method):
        teams.require(user, method)
        if (shared or external_workers) and (
            method.startswith(("task.", "approval.")) or method == "agent.run"
        ):
            raise JsonRpcError(INVALID_STATE, "use job.* in worker or shared mode")

    dispatcher.authorize = authorize
    teams.register(dispatcher)
    agent.register(dispatcher)
    releases = Releases(accounts, agent)
    releases.register(dispatcher)
    jobs = Jobs(accounts, store, spaces, agent, releases.lock)
    jobs.cluster = Cluster(jobs.db, external_workers, releases.profile)
    jobs.register(dispatcher)
    devices.register(dispatcher)
    writer_memory.register(dispatcher, accounts)
    connections: set[RpcConnection] = set()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        check_database(accounts)
        owner.acquire()
        try:
            async with spaces.stack:
                if shared:
                    from .postgres import leader

                    spaces.stack.enter_context(leader(deployment(root)))
                spaces.stack.push_async_callback(agent.close)
                await releases.load()
                await jobs.start()
                try:
                    yield
                finally:
                    await jobs.close()
        finally:
            owner.release()

    app = FastAPI(
        title="TaskMind Server",
        lifespan=lifespan,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.state.workspaces = spaces
    app.state.jobs = jobs
    jobs.cluster.register(dispatcher, app, jobs)

    @app.exception_handler(teams.WorkspaceDenied)
    async def forbidden(_: Request, __: teams.WorkspaceDenied):
        return JSONResponse(
            {"detail": "Workspace unavailable"},
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(AuthenticationError)
    async def unauthenticated(_: Request, __: AuthenticationError):
        return JSONResponse(
            {"detail": "Authentication failed"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
        )

    def check_storage():
        with closing(connect(accounts)) as db:
            db.execute("SELECT 1")

    storage_errors = (sqlite3.OperationalError,)
    if shared:
        from psycopg import OperationalError

        storage_errors += (OperationalError,)

        @app.exception_handler(OperationalError)
        async def unavailable(_: Request, __: OperationalError):
            return JSONResponse(
                {"detail": "Storage unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store", "Retry-After": "3"},
            )

    @app.get("/health")
    async def health():
        if shared:
            try:
                await asyncio.wait_for(asyncio.to_thread(check_storage), timeout=2)
            except (TimeoutError, ValueError, OSError):
                raise OperationalError("Storage unavailable") from None
        return {"status": "ok"}

    @app.post("/auth/login")
    async def login(request: Request):
        login_limit.check(request)
        username, password = await _credentials(request)
        async with login_limit.slots:
            token, user = await asyncio.to_thread(store.login, username, password)
        return JSONResponse(
            {"access_token": token, "token_type": "bearer", "user": asdict(user)},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/auth/me")
    async def me(request: Request):
        session = await _session(request.headers, store)
        return JSONResponse(
            asdict(session.principal), headers={"Cache-Control": "no-store"}
        )

    @app.post("/auth/logout")
    async def logout(request: Request):
        session = await _session(request.headers, store)
        await asyncio.to_thread(store.logout, session.token)
        await asyncio.gather(
            *(
                conn.disconnect(code=1008)
                for conn in connections
                if conn.session.token == session.token
            )
        )
        return Response(status_code=204)

    @app.get("/artifacts/{artifact_id}/content")
    async def download(artifact_id: str, request: Request):
        session = await _session(request.headers, store)
        if not _HEX_ID.fullmatch(artifact_id):
            raise HTTPException(404)
        space = await spaces.get(session.principal)
        service = space.artifact_service
        item = await service.store.get(artifact_id)
        if not item or not item.filename:
            raise HTTPException(404)
        if item.size_bytes is not None and item.size_bytes > _MAX_DOWNLOAD:
            raise HTTPException(413, "File exceeds server download limit")
        try:
            snapshot = await asyncio.to_thread(
                service.read_managed,
                item,
                max_content_bytes=_MAX_DOWNLOAD,
            )
        except (OSError, ValueError):
            raise HTTPException(404) from None
        if snapshot.content is None:
            raise HTTPException(413)
        await _check_http_session(session)
        name = quote(item.filename, safe="")
        return Response(
            content=snapshot.content,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{name}",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/rpc")
    async def http_rpc(request: Request):
        session = await _session(request.headers, store)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 65536:
                raise HTTPException(413)
            body.extend(chunk)
        try:
            parsed = parse_message(body.decode("utf8"))
        except (ValueError, RecursionError):
            raise HTTPException(400) from None
        call = parsed.request
        if not call:
            raise HTTPException(400, "Expected JSON-RPC request with an id")
        space = await spaces.get(session.principal)
        peer = _HttpPeer(session, space)
        await _check_http_session(session)
        ctx = RpcContext(space, peer, request_id=call.id)
        result = {"jsonrpc": "2.0", "id": call.id}
        try:
            result["result"] = await dispatcher.dispatch(call.method, call.params, ctx)
        except JsonRpcError as exc:
            result["error"] = exc.to_body()
        await _check_http_session(
            session, transferred=call.method == "team.transfer" and "result" in result
        )
        return JSONResponse(
            jsonable_encoder(result), headers={"Cache-Control": "no-store"}
        )

    async def expire_idle(conn: RpcConnection) -> None:
        # Active sockets revalidate each request and outgoing frame. This also
        # frees an idle subscription when a local operator disables its account.
        while not conn.is_closed:
            await asyncio.sleep(15)
            if not await conn.check_session():
                return

    @app.websocket("/rpc")
    async def rpc(socket: WebSocket):
        try:
            session = await _session(socket.headers, store)
            space = await spaces.get(session.principal)
            if not await session.active():
                raise AuthenticationError
        except AuthenticationError:
            await socket.close(code=1008)
            return
        except storage_errors:
            await socket.close(code=1013)
            return
        conn = RpcConnection(socket, dispatcher, space, space.hub, session=session)
        await socket.accept()
        connections.add(conn)
        await space.hub.register(conn)
        expiry = asyncio.create_task(expire_idle(conn))
        try:
            await conn.run()
        finally:
            expiry.cancel()
            await asyncio.gather(expiry, return_exceptions=True)
            connections.discard(conn)
            await space.hub.unregister(conn)
            # Shield accepted work from a closing WebSocket's cancellation scope.
            await asyncio.shield(conn.finish_requests())

    return app
