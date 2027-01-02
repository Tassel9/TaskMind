"""Durable pull queue. Workers never receive database or publication credentials."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from contextlib import suppress
from time import time

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from app.server.rpc import INVALID_STATE, JsonRpcError

from .database import postgres
from .journal import Journal, conflict, digest
from .teams import active_authority

NAME = re.compile(r"[a-zA-Z0-9._-]{1,64}")
TTL = 20


def _key(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Cluster:
    def __init__(self, journal, external: bool, profile: str, ttl: int = TTL):
        self.db = journal
        self.external = external
        self.profile = profile
        self.ttl = ttl
        self.cursor = ""
        self.last_actor = {}
        with journal._db() as db:
            db.executescript("""
            CREATE INDEX IF NOT EXISTS ready_queue
                ON server_jobs(status,version,workspace_id,user_id,run_at);
            CREATE TABLE IF NOT EXISTS worker_nodes (
                id TEXT PRIMARY KEY, credential TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL, capacity INTEGER NOT NULL,
                version TEXT NOT NULL, last_seen REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS worker_leases (
                job_id TEXT PRIMARY KEY REFERENCES server_jobs,
                worker_id TEXT NOT NULL REFERENCES worker_nodes,
                fence TEXT NOT NULL, expires REAL NOT NULL,
                started INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS worker_expiry ON worker_leases(expires);
            CREATE TABLE IF NOT EXISTS worker_history (
                seq INTEGER PRIMARY KEY, worker_id TEXT NOT NULL,
                job_id TEXT, action TEXT NOT NULL, created_at REAL NOT NULL
            );
            """)

    @staticmethod
    def _record(db, worker, job, action):
        db.execute(
            "INSERT INTO worker_history(worker_id,job_id,action,created_at)"
            " VALUES(?,?,?,?)",
            (worker, job, action, time()),
        )

    def enroll(self, name, capacity):
        if not NAME.fullmatch(name) or not 1 <= capacity <= 32:
            raise ValueError("Invalid worker name or capacity")
        token = secrets.token_urlsafe(32)
        with self.db._db(write=True) as db:
            if db.execute("SELECT id FROM worker_nodes WHERE id=?", (name,)).fetchone():
                raise ValueError("Use a new worker ID")
            db.execute(
                "INSERT INTO worker_nodes VALUES(?,?,'online',?,'',0)",
                (name, _key(token), capacity),
            )
            self._record(db, name, None, "enroll")
        return token

    def control(self, name, action, actor="operator"):
        if action not in {"drain", "resume", "disable"}:
            raise conflict()
        state = {"drain": "draining", "resume": "online", "disable": "disabled"}[action]
        with self.db._db(write=True) as db:
            if not db.execute(
                "UPDATE worker_nodes SET state=? WHERE id=? AND state<>'disabled'",
                (state, name),
            ).rowcount:
                raise conflict()
            if action == "disable":
                db.execute(
                    "UPDATE worker_leases SET expires=0 WHERE worker_id=?", (name,)
                )
            self._record(db, name, None, action + ":" + actor)
        return {"ok": True}

    def status(self):
        with self.db._db() as db:
            workers = []
            for row in db.execute("""
                SELECT w.id, w.state, w.capacity, w.version, w.last_seen,
                (SELECT count(*) FROM worker_leases l WHERE l.worker_id=w.id) AS running
                FROM worker_nodes w ORDER BY w.id
            """):
                data = dict(row)
                if data["state"] == "online" and time() - data["last_seen"] > self.ttl:
                    data["state"] = "offline"
                workers.append(data)
            counts = {
                r["status"]: r["n"]
                for r in db.execute(
                    "SELECT status,count(*) AS n FROM server_jobs GROUP BY status"
                )
            }
        return {
            "workers": workers,
            "external": self.external,
            "storage": "postgresql" if postgres(self.db.path) else "sqlite",
            "queued": sum(counts.get(k, 0) for k in ("ready", "queued", "reserving")),
            **{k: counts.get(k, 0) for k in ("running", "review", "completed")},
        }

    def recover(self, version):
        with self.db._db(write=True) as db:
            rows = db.execute(
                """
                SELECT l.worker_id,l.started,j.* FROM worker_leases l
                JOIN server_jobs j ON j.id=l.job_id
                WHERE l.expires<=? OR j.status<>'running' OR j.version<>?
            """,
                (time(), version),
            ).fetchall()
            for row in rows:
                job = dict(row)
                key = job["id"]
                if job["status"] == "running":
                    if job["version"] != version:
                        Journal._change(db, job, "expired", error="执行版本已撤销")
                    elif (
                        job["started"]
                        and not db.execute(
                            "SELECT 1 FROM worker_results WHERE job_id=?", (key,)
                        ).fetchone()
                    ):
                        Journal._change(
                            db, job, "review", error="执行节点失联，请核对模型调用"
                        )
                    else:
                        Journal._change(db, job, "ready")
                self._record(db, job["worker_id"], key, "lease-ended")
                db.execute("DELETE FROM worker_leases WHERE job_id=?", (key,))

    @staticmethod
    def _authenticate(db, token):
        node = db.execute(
            "SELECT * FROM worker_nodes WHERE credential=? AND state<>'disabled'",
            (_key(token),),
        ).fetchone()
        if not node:
            raise PermissionError
        return node

    def call(self, token, method, data, agent):
        if not self.external or agent.profile_unavailable:
            raise conflict()
        with self.db._db(write=True) as db:
            node = self._authenticate(db, token)
            worker = node["id"]
            now = time()
            if method == "claim":
                if (
                    data.get("profile") != self.profile
                    or type(data.get("protocol")) is not int
                    or data["protocol"] != 1
                    or not isinstance(data.get("version"), str)
                    or not NAME.fullmatch(str(data.get("version", "")))
                ):
                    raise conflict()
                db.execute(
                    "UPDATE worker_nodes SET version=?,last_seen=? WHERE id=?",
                    (data["version"], now, worker),
                )
                if node["state"] != "online" or not agent.version:
                    return {"lease": None, "state": node["state"]}
                count = db.execute(
                    "SELECT count(*) FROM worker_leases WHERE worker_id=?", (worker,)
                ).fetchone()[0]
                if count >= node["capacity"]:
                    return {"lease": None}
                row = db.execute(
                    "SELECT workspace_id FROM server_jobs "
                    "WHERE status='ready' AND version=? "
                    "ORDER BY (workspace_id<=?),workspace_id LIMIT 1",
                    (agent.version, self.cursor),
                ).fetchone()
                if not row:
                    return {"lease": None}
                self.cursor = row["workspace_id"]
                row = db.execute(
                    "SELECT * FROM server_jobs WHERE status='ready' AND version=? "
                    "AND workspace_id=? "
                    "ORDER BY (user_id<=?),user_id,run_at,rowid LIMIT 1",
                    (agent.version, self.cursor, self.last_actor.get(self.cursor, "")),
                ).fetchone()
                job = dict(row)
                self.last_actor[self.cursor] = job["user_id"]
                fence = secrets.token_hex(24)
                db.execute(
                    "INSERT INTO worker_leases VALUES(?,?,?,?,0)",
                    (job["id"], worker, fence, now + self.ttl),
                )
                Journal._change(db, job, "running")
                self._record(db, worker, job["id"], "claim")
                return {"lease": {"job_id": job["id"], "fence": fence}, "ttl": self.ttl}

            key = data.get("job_id")
            if not isinstance(key, str) or not isinstance(data.get("fence"), str):
                raise conflict()
            row = db.execute(
                "SELECT j.*,l.started FROM server_jobs j JOIN worker_leases l "
                "ON j.id=l.job_id WHERE j.id=? AND l.worker_id=? AND l.fence=? "
                "AND l.expires>? AND j.status='running' AND j.version=?",
                (key, worker, data["fence"], now, agent.version),
            ).fetchone()
            if not row:
                raise conflict()
            job = dict(row)
            if not active_authority(
                db, job["user_id"], job["workspace_id"], key, "job.submit"
            ):
                if (
                    method == "checkpoint"
                    and job["started"]
                    and type(data.get("tokens")) is int
                    and 0 <= data["tokens"] < 2**31
                ):
                    db.execute(
                        "UPDATE server_jobs SET tokens=? WHERE id=?",
                        (data["tokens"], key),
                    )
                Journal._change(db, job, "cancelled", error="执行权限已撤销")
                db.execute("DELETE FROM worker_leases WHERE job_id=?", (key,))
                return {"cancelled": True}
            db.execute("UPDATE worker_nodes SET last_seen=? WHERE id=?", (now, worker))
            if method == "renew":
                db.execute(
                    "UPDATE worker_leases SET expires=? WHERE job_id=?",
                    (now + self.ttl, key),
                )
                return {"ok": True}
            result = db.execute(
                "SELECT * FROM worker_results WHERE job_id=?", (key,)
            ).fetchone()
            if method == "start":
                if result:
                    return {"checkpoint": True}
                if job["started"]:
                    raise conflict()
                db.execute("UPDATE worker_leases SET started=1 WHERE job_id=?", (key,))
                self._record(db, worker, key, "start")
                text = f"{job['title']}\n{job['description']}"
                if job["content"] is not None:
                    if digest(job["content"]) != job["input_digest"]:
                        raise conflict()
                    text += f"\n\n附件内容\n{job['content']}"
                return {
                    "prompt": text,
                    "instruction": agent.prompt,
                    "version": agent.version,
                }
            if method == "checkpoint" and job["started"]:
                draft, tokens = data.get("draft"), data.get("tokens")
                if (
                    not isinstance(draft, str)
                    or not draft.strip()
                    or "\x00" in draft
                    or len(draft.encode()) > 60000
                    or type(tokens) is not int
                    or not 0 <= tokens < 2**31
                ):
                    raise conflict()
                if result:
                    if result["draft"] != draft or tokens != result["tokens"]:
                        raise conflict()
                else:
                    db.execute(
                        "INSERT INTO worker_results VALUES(?,?,?,?)",
                        (key, draft, digest(draft), tokens),
                    )
                    db.execute(
                        "UPDATE server_jobs SET tokens=? WHERE id=?", (tokens, key)
                    )
                    self._record(db, worker, key, "checkpoint")
                return {"ok": True}
            if (
                method == "finish"
                and result
                and digest(result["draft"]) == result["checksum"]
            ):
                Journal._change(
                    db,
                    job,
                    "pending",
                    draft=result["draft"],
                    draft_digest=result["checksum"],
                    tokens=result["tokens"],
                    expires_at=int(now) + 86400,
                )
            elif method == "uncertain" and job["started"] and not result:
                Journal._change(db, job, "review", error="模型结果待核实")
            else:
                raise conflict()
            db.execute("DELETE FROM worker_leases WHERE job_id=?", (key,))
            self._record(db, worker, key, method)
            return {"ok": True}

    def register(self, dispatcher, app, jobs):
        async def status(params, ctx):
            if params or not ctx.principal.is_admin or ctx.request_id is None:
                raise JsonRpcError(INVALID_STATE, "administrator required")
            return await asyncio.to_thread(self.status)

        dispatcher.register("cluster.status", status)
        for action in ("drain", "resume", "disable"):

            async def change(params, ctx, action=action):
                if (
                    not ctx.principal.is_admin
                    or ctx.request_id is None
                    or set(params) != {"worker_id"}
                    or not isinstance(params["worker_id"], str)
                    or not await ctx.connection.session.active()
                ):
                    raise conflict()
                return await asyncio.to_thread(
                    self.control, params["worker_id"], action, ctx.principal.user_id
                )

            dispatcher.register("cluster." + action, change)

        @app.post("/worker/{method}")
        async def worker(method: str, request: Request):
            import json

            headers = request.headers.getlist("authorization")
            if len(headers) != 1 or not re.fullmatch(
                r"Worker [a-zA-Z0-9_-]{43}", headers[0]
            ):
                raise HTTPException(401)
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 400000:
                    raise HTTPException(413)
            try:
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError
                async with jobs.release_lock:
                    reply = await asyncio.to_thread(
                        self.call, headers[0][7:], method, data, jobs.agent
                    )
                if method in ("finish", "uncertain") or reply.get("cancelled"):
                    jobs.wake.set()
                changed = (reply.get("lease") or data).get("job_id")
                if changed and (
                    method in ("finish", "uncertain", "claim") or reply.get("cancelled")
                ):
                    with suppress(Exception):
                        await jobs.notify_worker(changed)
                return JSONResponse(reply, headers={"Cache-Control": "no-store"})
            except PermissionError:
                raise HTTPException(401) from None
            except (ValueError, TypeError, RecursionError, JsonRpcError):
                raise HTTPException(409, "Worker request unavailable") from None
