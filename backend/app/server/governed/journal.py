"""Durable server jobs. No network calls or file publication inside transactions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import time
from uuid import uuid4

from app.server.rpc import INVALID_STATE, RESOURCE_NOT_FOUND, JsonRpcError

from . import devices
from .identity import Principal


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def conflict() -> JsonRpcError:
    return JsonRpcError(INVALID_STATE, "job state or request key conflict")


class Journal:
    def __init__(self, path: Path):
        self.path = path
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS server_jobs(
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users,
                    workspace_id TEXT NOT NULL, version TEXT NOT NULL,
                    title TEXT NOT NULL, description TEXT NOT NULL,
                    filename TEXT, content TEXT, input_digest TEXT, grant_id TEXT,
                    created_at INTEGER NOT NULL, run_at INTEGER NOT NULL,
                    status TEXT NOT NULL, draft TEXT, draft_digest TEXT,
                    expires_at INTEGER, tokens INTEGER,
                    artifact_id TEXT, error TEXT, decided_by TEXT
                );
                CREATE INDEX IF NOT EXISTS job_due ON server_jobs(status,run_at);
                CREATE INDEX IF NOT EXISTS job_private
                    ON server_jobs(workspace_id,user_id,created_at DESC);
                CREATE TABLE IF NOT EXISTS job_requests(
                    user_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
                    request_key TEXT NOT NULL, digest TEXT NOT NULL,
                    job_id TEXT NOT NULL REFERENCES server_jobs,
                    PRIMARY KEY(workspace_id,user_id,request_key)
                );
                CREATE TABLE IF NOT EXISTS job_events(
                    seq INTEGER PRIMARY KEY,
                    job_id TEXT NOT NULL REFERENCES server_jobs,
                    created_at INTEGER NOT NULL, status TEXT NOT NULL,
                    actor TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS job_events_id ON job_events(job_id,seq);
            """)

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def _get(db, owner: Principal, job_id: str) -> dict:
        row = db.execute(
            "SELECT * FROM server_jobs WHERE id=? AND workspace_id=? AND user_id=?",
            (job_id, owner.workspace_id, owner.user_id),
        ).fetchone()
        if not row:
            raise JsonRpcError(RESOURCE_NOT_FOUND, "job not found")
        return dict(row)

    @staticmethod
    def _event(db, job_id: str, state: str, actor: str = "server") -> None:
        db.execute(
            "INSERT INTO job_events(job_id,created_at,status,actor) VALUES(?,?,?,?)",
            (job_id, int(time()), state, actor),
        )

    @staticmethod
    def _change(db, job: dict, status: str, actor: str = "server", **fields) -> None:
        fields["status"] = status
        assignments = ",".join(f"{key}=?" for key in fields)
        changed = db.execute(
            f"UPDATE server_jobs SET {assignments} WHERE id=? AND status=?",
            (*fields.values(), job["id"], job["status"]),
        )
        if changed.rowcount != 1:
            raise conflict()
        Journal._event(db, job["id"], status, actor)
        job.update(fields)

    def list(self, owner: Principal) -> list[dict]:
        with self._db() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT id,title,description,filename,grant_id,version,created_at,"
                    "run_at,status,artifact_id,error,expires_at,NULL AS draft "
                    "FROM server_jobs WHERE workspace_id=? AND user_id=? "
                    "ORDER BY created_at DESC,rowid DESC LIMIT 100",
                    (owner.workspace_id, owner.user_id),
                )
            ]

    def get(self, owner: Principal, job_id: str) -> dict:
        with self._db() as db:
            return self._get(db, owner, job_id)

    def audit(self, owner: Principal, job_id: str) -> dict:
        with self._db() as db:
            job = self._get(db, owner, job_id)
            events = [
                dict(row)
                for row in db.execute(
                    "SELECT seq,created_at,status,actor FROM job_events "
                    "WHERE job_id=? ORDER BY seq",
                    (job_id,),
                )
            ]
            return {
                "job_id": job_id,
                "events": events,
                **{
                    k: job[k]
                    for k in (
                        "user_id",
                        "workspace_id",
                        "version",
                        "input_digest",
                        "draft_digest",
                        "tokens",
                        "decided_by",
                        "artifact_id",
                    )
                },
            }

    def request(
        self,
        owner: Principal,
        method: str,
        data: dict,
        version: str,
        *,
        workspace_root: Path | None = None,
    ) -> dict:
        key = data.get("request_key")
        signature = digest(json.dumps([method, data], sort_keys=True))
        now = int(time())
        with self._db(write=True) as db:
            if not db.execute(
                "SELECT 1 FROM users WHERE user_id=? AND workspace_id=? AND disabled=0",
                (owner.user_id, owner.workspace_id),
            ).fetchone():
                raise conflict()
            if key:
                previous = db.execute(
                    "SELECT job_id,digest FROM job_requests "
                    "WHERE user_id=? AND workspace_id=? AND request_key=?",
                    (owner.user_id, owner.workspace_id, key),
                ).fetchone()
                if previous:
                    if previous["digest"] != signature:
                        raise conflict()
                    return self._get(db, owner, previous["job_id"])

            if method == "job.submit":
                if not version:
                    raise JsonRpcError(INVALID_STATE, "no published agent")
                job_id = uuid4().hex
                grant = data.get("grant_id")
                run_at = data.get("run_at", now)
                if grant:
                    if workspace_root is None:
                        raise conflict()
                    try:
                        devices.bind_job(
                            db, workspace_root, owner.user_id, grant, job_id, run_at
                        )
                    except ValueError:
                        raise JsonRpcError(
                            INVALID_STATE, "device grant unavailable"
                        ) from None
                db.execute(
                    "INSERT INTO server_jobs(id,user_id,workspace_id,version,title,"
                    "description,filename,content,input_digest,grant_id,created_at,"
                    "run_at,status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job_id,
                        owner.user_id,
                        owner.workspace_id,
                        version,
                        data["title"],
                        data["description"],
                        data.get("filename"),
                        data.get("content"),
                        digest(data["content"]) if "content" in data else None,
                        grant,
                        now,
                        run_at,
                        "queued",
                    ),
                )
                self._event(db, job_id, "queued", owner.user_id)
                job = self._get(db, owner, job_id)
            else:
                job = self._get(db, owner, data["job_id"])
                if method == "job.cancel":
                    if job["status"] in ("queued", "reserving", "waiting_device"):
                        if job["grant_id"]:
                            if workspace_root is None:
                                raise conflict()
                            devices.cancel_job(
                                db,
                                workspace_root,
                                owner.user_id,
                                job["grant_id"],
                                job["id"],
                            )
                        self._change(db, job, "cancelled", owner.user_id)
                    elif job["status"] != "cancelled":
                        raise conflict()
                else:
                    approved = data["decision"] == "approve"
                    if job["status"] == "pending":
                        if job["expires_at"] <= now or job["version"] != version:
                            self._change(
                                db, job, "expired", error="审批已过期或配置已变更"
                            )
                        else:
                            self._change(
                                db,
                                job,
                                "publishing" if approved else "denied",
                                owner.user_id,
                                decided_by=owner.user_id,
                            )
                    elif job["status"] not in (
                        ("publishing", "completed", "expired")
                        if approved
                        else ("denied", "expired")
                    ):
                        raise conflict()
            if key:
                db.execute(
                    "INSERT INTO job_requests VALUES(?,?,?,?,?)",
                    (owner.user_id, owner.workspace_id, key, signature, job["id"]),
                )
            return job

    def change(self, job: dict, status: str, **fields) -> dict:
        updated = job.copy()
        with self._db(write=True) as db:
            self._change(db, updated, status, **fields)
        return updated

    def recover(self) -> None:
        # Single host ownership is acquired before recovery. Never reissue a
        # possibly billed model call just because its reply was not persisted.
        with self._db(write=True) as db:
            for row in db.execute("SELECT * FROM server_jobs WHERE status='running'"):
                self._change(
                    db, dict(row), "review", error="服务中断，请核对本次模型调用"
                )

    def due(self, version: str) -> list[dict]:
        now = int(time())
        with self._db() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT id,user_id,workspace_id,status FROM server_jobs "
                    "WHERE status IN ('reserving','publishing') "
                    "OR (status IN ('queued','waiting_device') AND run_at<=?) "
                    "OR (status='pending' AND expires_at<=?) "
                    "OR (status IN ('pending','queued','waiting_device') AND "
                    "(version<>? OR user_id IN "
                    "(SELECT user_id FROM users WHERE disabled=1))) "
                    "ORDER BY (status='waiting_device'), run_at, rowid",
                    (now, now, version),
                )
            ]
