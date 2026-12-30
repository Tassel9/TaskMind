"""Workspace settings and authenticated per-conversation job management."""

from __future__ import annotations

SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_setting(
 id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS by_owner_parent ON jobs(owner,parent);
CREATE INDEX IF NOT EXISTS by_owner_seq ON jobs(owner,seq DESC);
"""


class DesktopJobs:
    def setting(self):
        with self.tx(write=False) as db:
            row = db.execute(
                "SELECT enabled FROM desktop_setting WHERE id=1"
            ).fetchone()
            return row[0] if row else None

    def configure(self, level, connected):
        with self.tx() as db:
            if not connected():
                raise PermissionError("Desktop disconnected")
            db.execute("INSERT OR REPLACE INTO desktop_setting VALUES(1,?)", (level,))
            # Commit the stop and its receipts atomically. Restart cannot reclaim
            # pre-disable work even if the host exits before the workers unwind.
            return [] if level else self._cancel(db, "1=?", 1)

    def cancel_job(self, owner, job, connected):
        with self.tx() as db:
            if not connected():
                raise PermissionError("Desktop disconnected")
            if not db.execute(
                "SELECT 1 FROM jobs WHERE owner=? AND job=?",
                (owner, job),
            ).fetchone():
                raise PermissionError("Unknown child job")
            return self._cancel(db, "job=?", job)

    def recent(self, owner, parent=None):
        query = (
            "SELECT j.job AS job_id,j.sid AS session_id,j.parent AS parent_run_id,"
            "j.prompt AS task,j.status,j.output,j.error,j.request,"
            "b.job IS NOT NULL AS background FROM jobs j "
            "LEFT JOIN background b USING(job) WHERE j.owner=? "
        )
        if parent:
            query += "AND j.parent=? ORDER BY j.seq"
        else:
            query += (
                "ORDER BY j.status IN ('queued','running') DESC,j.seq DESC LIMIT 60"
            )
        with self.tx(write=False) as db:
            rows = db.execute(query, (owner, parent) if parent else (owner,))
            results = []
            for row in rows:
                item = dict(row)
                item["background"] = bool(item["background"])
                request = item.pop("request")
                parts = request.split(":")
                if (
                    len(parts) == 4
                    and parts[0] == "team"
                    and parts[1] == item["parent_run_id"]
                    and parts[2] in ("write", "compare")
                    and parts[3] in ("draft", "review")
                ):
                    item.update(mode=parts[2], role=parts[3])
                else:
                    item["task"] = item["task"].split("\n以下为本任务新消息，", 1)[0]
                results.append(item)
            return results
