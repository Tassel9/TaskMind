"""Durable acquisition and termination. Each run ID is a lease fencing token."""

from __future__ import annotations

import time

LIFETIME_SCHEMA = """
CREATE TABLE IF NOT EXISTS background(
 job TEXT PRIMARY KEY REFERENCES jobs(job) ON DELETE CASCADE,
 reservations INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tombstones(owner TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS stopped_parents(parent TEXT PRIMARY KEY);
"""


class Lifecycle:
    def _cancel(self, db, where, target):
        rows = db.execute(
            "UPDATE jobs SET status='cancelled' WHERE "
            + where
            + " AND status IN ('queued','running') RETURNING *",
            (target,),
        ).fetchall()
        for r in rows:
            self._receipt(db, r)
        return [r["job"] for r in rows]

    def stop(self, owner, sid):
        with self.tx() as db:
            if not db.execute(
                "UPDATE sessions SET stopped=1 WHERE sid=? AND owner=?", (sid, owner)
            ).rowcount:
                raise PermissionError("Unknown child session")
            return self._cancel(db, "sid=?", sid)

    def stop_parent(self, parent):
        with self.tx() as db:
            db.execute("INSERT OR IGNORE INTO stopped_parents VALUES(?)", (parent,))
            # Revoke pending instructions even if another run already saw
            # them. Its commit compares the complete set of bound IDs.
            db.execute(
                "DELETE FROM inbox WHERE applied IS NULL AND (parent=? OR "
                "parent IN (SELECT 'peer:'||job FROM jobs WHERE parent=?))",
                (parent, parent),
            )
            return self._cancel(db, "parent=?", parent)

    def purge(self, owner):
        with self.tx() as db:
            db.execute("INSERT OR IGNORE INTO tombstones VALUES(?)", (owner,))
            jobs = [
                r[0]
                for r in db.execute(
                    "SELECT job FROM jobs WHERE owner=? AND status='running'", (owner,)
                )
            ]
            db.execute("DELETE FROM sessions WHERE owner=?", (owner,))
            return jobs

    def fetch(self, owner, job):
        with self.tx(write=False) as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE job=? AND owner=?", (job, owner)
            ).fetchone()
            if not row:
                raise PermissionError("Unknown child job")
            return self.present(row, db)

    def candidates(self, limit):
        with self.tx() as db:
            now = time.time()
            self.expire(db)
            db.execute(
                "UPDATE jobs SET status='queued',run=NULL,lease=NULL "
                "WHERE status='running' AND lease<=? "
                "AND job IN (SELECT job FROM background)",
                (now,),
            )
            return [
                tuple(r)
                for r in db.execute(
                    """
                SELECT j.owner,j.job FROM jobs j JOIN background b ON j.job=b.job
                WHERE j.status='queued' AND NOT EXISTS(
                    SELECT 1 FROM jobs older WHERE older.sid=j.sid AND older.seq<j.seq
                    AND older.status IN ('queued','running'))
                ORDER BY j.seq LIMIT ?""",
                    (limit,),
                )
            ]

    def reserve(self, job, run):
        with self.tx() as db:
            self.expire(db)
            row = db.execute(
                "SELECT lease FROM jobs WHERE job=? AND run=? AND status='running'",
                (job, run),
            ).fetchone()
            if not row:
                return False
            if row["lease"] is None:
                return True
            if row["lease"] <= time.time():
                return False
            return bool(
                db.execute(
                    "UPDATE background SET reservations=reservations+1 "
                    "WHERE job=? AND reservations<4",
                    (job,),
                ).rowcount
            )

    def renew(self, job, run, seconds):
        with self.tx() as db:
            now = time.time()
            return bool(
                db.execute(
                    "UPDATE jobs SET lease=? WHERE job=? AND run=? AND "
                    "status='running' AND lease>? AND deadline>?",
                    (now + seconds, job, run, now, now),
                ).rowcount
            )

    def release(self, job, run):
        with self.tx() as db:
            db.execute(
                "UPDATE jobs SET status='queued',lease=NULL,run=NULL WHERE job=? "
                "AND run=? AND status='running' AND lease IS NOT NULL",
                (job, run),
            )
