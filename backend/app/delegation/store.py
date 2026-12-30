"""Persistence for isolated child conversations. No inference while holding a lock."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from .desktop import SCHEMA as DESKTOP_SCHEMA
from .desktop import DesktopJobs
from .lifetime import LIFETIME_SCHEMA, Lifecycle
from .mail import MAIL_SCHEMA, Mail
from .routing import ROUTE_SCHEMA, Routing

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
 sid TEXT PRIMARY KEY, owner TEXT NOT NULL, stopped INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs(
 seq INTEGER PRIMARY KEY, job TEXT NOT NULL UNIQUE,
 sid TEXT NOT NULL REFERENCES sessions(sid) ON DELETE CASCADE,
 owner TEXT NOT NULL, parent TEXT NOT NULL,
 request TEXT NOT NULL, fingerprint TEXT NOT NULL, prompt TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued', run TEXT, output TEXT, usage TEXT, error TEXT,
 attempts INTEGER NOT NULL DEFAULT 0, lease REAL, deadline REAL NOT NULL,
 UNIQUE(owner,parent,request)
);
CREATE INDEX IF NOT EXISTS by_session ON jobs(sid,seq);
"""


def uid():
    return uuid4().hex


def digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def validate(text: str, bound: int = 12000):
    if not isinstance(text, str) or not text.strip() or len(text) > bound:
        raise ValueError("Missing or oversized delegation input")


def public(row, db):
    state = dict(
        session_id=row["sid"],
        job_id=row["job"],
        run_id=row["run"],
        status=row["status"],
        output=row["output"],
        error=row["error"],
        usage=json.loads(row["usage"] or "{}"),
        attempts=row["attempts"],
    )

    if row["status"] == "completed":
        target = db.execute(
            "SELECT target FROM routes WHERE job=?", (row["job"],)
        ).fetchone()
        if target:
            state["delivered_to"] = target[0]
    return state


class Store(Mail, Lifecycle, Routing, DesktopJobs):
    present = staticmethod(public)

    def __init__(self, path: Path):
        self.path = Path(path)
        self.accepting = True

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                SCHEMA + MAIL_SCHEMA + LIFETIME_SCHEMA + ROUTE_SCHEMA + DESKTOP_SCHEMA
            )

    @contextmanager
    def tx(self, *, write=True):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def session(db, owner, sid):
        row = db.execute(
            "SELECT * FROM sessions WHERE owner=? AND sid=?", (owner, sid)
        ).fetchone()
        if not row or row["stopped"]:
            raise PermissionError("Child unavailable in this conversation")
        return row

    def submit(
        self,
        owner,
        parent,
        request,
        task,
        sid,
        *,
        background=False,
        deliver_to=None,
        mark_new=False,
    ):
        for name in (owner, parent, request):
            validate(name, 512)
        validate(task)
        stamp = (
            digest(sid, task, background)
            if deliver_to is None
            else digest(sid, task, background, deliver_to)
        )
        with self.tx() as db:
            self.check_owner(db, owner, parent)
            old = db.execute(
                "SELECT * FROM jobs WHERE owner=? AND parent=? AND request=?",
                (owner, parent, request),
            ).fetchone()
            if old:
                if old["fingerprint"] != stamp:
                    raise ValueError("Request ID was already used with another input")
                return public(old, db)
            if background:
                if (
                    db.execute(
                        "SELECT count(*) FROM jobs JOIN background USING(job) "
                        "WHERE owner=? AND status IN ('queued','running')",
                        (owner,),
                    ).fetchone()[0]
                    >= 12
                ):
                    raise ValueError("Pending child limit")
                if (
                    db.execute(
                        "SELECT count(*) FROM jobs JOIN background USING(job) "
                        "WHERE parent=?",
                        (parent,),
                    ).fetchone()[0]
                    >= 8
                ):
                    raise ValueError("Child launch budget exhausted")
            if sid is None:
                sid = uid()
                db.execute("INSERT INTO sessions(sid,owner) VALUES(?,?)", (sid, owner))
            else:
                self.session(db, owner, sid)
            row = db.execute(
                "INSERT INTO jobs(job,sid,owner,"
                "parent,request,fingerprint,prompt,deadline)"
                " VALUES(?,?,?,?,?,?,?,?) RETURNING *",
                (
                    uid(),
                    sid,
                    owner,
                    parent,
                    request,
                    stamp,
                    task,
                    time.time() + (300 if background else 120),
                ),
            ).fetchone()
            if deliver_to is not None:
                if deliver_to == sid:
                    raise ValueError("Self delivery is forbidden")
                self.session(db, owner, deliver_to)
                db.execute("INSERT INTO routes VALUES(?,?)", (row["job"], deliver_to))
            if background:
                db.execute("INSERT INTO background(job) VALUES(?)", (row["job"],))
            result = public(row, db)
            if mark_new:
                result["_new"] = True
            return result

    @staticmethod
    def expire(db):
        now = time.time()
        expired = db.execute(
            "UPDATE jobs SET status='failed',error='deadline' "
            "WHERE status IN ('queued','running') AND deadline<=? RETURNING *",
            (now,),
        ).fetchall()
        for row in expired:
            Mail._receipt(db, row)

    def claim(self, owner, job, *, lease_seconds=None):
        with self.tx() as db:
            self.expire(db)
            row = db.execute(
                "SELECT * FROM jobs WHERE job=? AND owner=?", (job, owner)
            ).fetchone()
            if not row:
                raise PermissionError("Unknown child job")
            if row["status"] != "queued":
                return public(row, db), None
            if db.execute(
                "SELECT 1 FROM jobs WHERE sid=? AND seq<? "
                "AND status IN ('queued','running')",
                (row["sid"], row["seq"]),
            ).fetchone():
                return public(row, db), None
            bg = db.execute("SELECT 1 FROM background WHERE job=?", (job,)).fetchone()
            if bool(bg) != (lease_seconds is not None):
                raise ValueError("Job type mismatch")
            lease = time.time() + lease_seconds if bg else None
            row = db.execute(
                "UPDATE jobs SET status='running',attempts=attempts+1,run=?,lease=? "
                "WHERE job=? RETURNING *",
                (uid(), lease, job),
            ).fetchone()
            history = db.execute(
                "SELECT prompt,output FROM jobs WHERE sid=? AND seq<? "
                "AND status='completed' ORDER BY seq DESC LIMIT 16",
                (row["sid"], row["seq"]),
            ).fetchall()
            task, cursor = self._input(db, row, first=row["attempts"] == 1)
            # Keep a contiguous suffix of whole exchanges. A mailbox-heavy
            # session must not expand to 16 full inboxes on each follow-up.
            turns = []
            remaining = 48000
            for question, answer in history:
                remaining -= len(question) + len(answer)
                if remaining < 0:
                    break
                turns.append((question, answer))
            return public(row, db), dict(task=task, cursor=cursor, history=turns[::-1])

    def finish(self, job, run, output, usage, error=None, *, cursor=0, rounds=1):
        with self.tx() as db:
            self.expire(db)
            existing = db.execute(
                "SELECT * FROM jobs WHERE job=? AND run=? AND status='running'",
                (job, run),
            ).fetchone()
            if not existing:
                expired = db.execute(
                    "SELECT * FROM jobs WHERE job=? AND run=? AND error='deadline'",
                    (job, run),
                ).fetchone()
                if expired:
                    return public(expired, db)
                raise RuntimeError("Child attempt no longer current")
            if existing["lease"] is not None and existing["lease"] <= time.time():
                raise RuntimeError("Child attempt no longer current")
            prompt, now = self._input(db, existing, first=False)
            if not error and now != cursor:
                if rounds < 3:
                    return {"status": "steered", "task": prompt, "cursor": now}
                error, output = "too_many_updates", None
            if not error:
                try:
                    self._route(db, existing, output)
                except (PermissionError, ValueError):
                    error, output = "peer_delivery_rejected", None
            row = db.execute(
                "UPDATE jobs SET status=?,output=?,"
                "usage=?,error=?,prompt=? WHERE job=? "
                "AND run=? AND status='running' RETURNING *",
                (
                    "failed" if error else "completed",
                    output,
                    json.dumps(usage),
                    error,
                    prompt,
                    job,
                    run,
                ),
            ).fetchone()
            if not row:
                raise RuntimeError("Child attempt no longer current")
            self._receipt(db, row)
            return public(row, db)

    def abandon(self, job, run):
        with self.tx() as db:
            row = db.execute(
                "UPDATE jobs SET status='cancelled' WHERE job=? "
                "AND (status='queued' OR (status='running' AND run=?)) RETURNING *",
                (job, run),
            ).fetchone()
            if row:
                self._receipt(db, row)
