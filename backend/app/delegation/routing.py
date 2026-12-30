"""A parent authorizes one result edge, never a writable child-selected address."""

from __future__ import annotations

from uuid import uuid4

ROUTE_SCHEMA = """
CREATE TABLE IF NOT EXISTS openings(
 owner TEXT NOT NULL,parent TEXT NOT NULL,request TEXT NOT NULL,
 sid TEXT REFERENCES sessions(sid) ON DELETE CASCADE,
 PRIMARY KEY(owner,parent,request)
);
CREATE TABLE IF NOT EXISTS routes(
 job TEXT PRIMARY KEY REFERENCES jobs(job) ON DELETE CASCADE,
 target TEXT NOT NULL REFERENCES sessions(sid) ON DELETE CASCADE
);
"""


class Routing:
    def check_owner(self, db, owner, parent):
        if (
            not self.accepting
            or db.execute("SELECT 1 FROM tombstones WHERE owner=?", (owner,)).fetchone()
            or db.execute(
                "SELECT 1 FROM stopped_parents WHERE parent=?", (parent,)
            ).fetchone()
        ):
            raise PermissionError("Closed owner or run")

    def open(self, owner, parent, request):
        if not all(
            isinstance(k, str) and k.strip() and len(k) <= 512
            for k in (owner, parent, request)
        ):
            raise ValueError("Missing host identity")
        with self.tx() as db:
            self.check_owner(db, owner, parent)
            old = db.execute(
                "SELECT sid FROM openings WHERE owner=? AND parent=? AND request=?",
                (owner, parent, request),
            ).fetchone()
            if old:
                self.session(db, owner, old[0])
                return {"session_id": old[0]}
            sid = uuid4().hex
            db.execute("INSERT INTO sessions(sid,owner) VALUES(?,?)", (sid, owner))
            db.execute(
                "INSERT INTO openings VALUES(?,?,?,?)", (owner, parent, request, sid)
            )
            return {"session_id": sid}

    def _route(self, db, row, output):
        route = db.execute(
            "SELECT target FROM routes WHERE job=?", (row["job"],)
        ).fetchone()
        if route:
            target = route[0]
            self.session(db, row["owner"], target)
            if not isinstance(output, str) or not output.strip() or len(output) > 4000:
                raise ValueError("Invalid peer output")
            self._post(
                db,
                row["owner"],
                "peer:" + row["job"],
                target,
                output,
                "steer",
                row["job"],
                sender=row["sid"],
            )
