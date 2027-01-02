"""Team authorization and accounting inside the accounts/job transaction."""

from __future__ import annotations

import sqlite3
from time import time

from app.server.rpc import INVALID_STATE, JsonRpcError

from .identity import AuthenticationError, Principal, _principal


class WorkspaceDenied(AuthenticationError):
    """A valid account has no active membership for the requested space."""


def initialize(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS team_organizations(
            organization_id TEXT PRIMARY KEY,
            name TEXT NOT NULL, owner_id TEXT NOT NULL REFERENCES users(user_id)
        );
        CREATE TABLE IF NOT EXISTS teams(
            workspace_id TEXT PRIMARY KEY, name TEXT NOT NULL,
            organization_id TEXT NOT NULL
                REFERENCES team_organizations(organization_id),
            quota INTEGER NOT NULL CHECK(quota>=0)
        );
        CREATE TABLE IF NOT EXISTS team_members(
            workspace_id TEXT NOT NULL REFERENCES teams(workspace_id),
            user_id TEXT NOT NULL REFERENCES users(user_id),
            role TEXT NOT NULL
                CHECK(role IN ('owner','admin','runner','approver','viewer')),
            membership_id TEXT NOT NULL UNIQUE,
            PRIMARY KEY(workspace_id,user_id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS team_owner ON team_members(workspace_id)
            WHERE role='owner';
        CREATE INDEX IF NOT EXISTS team_users ON team_members(user_id);
        CREATE TABLE IF NOT EXISTS team_services(
            user_id TEXT PRIMARY KEY REFERENCES users(user_id),
            workspace_id TEXT NOT NULL REFERENCES teams(workspace_id),
            expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS team_ledger(
            job_id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL REFERENCES teams(workspace_id),
            utc_day INTEGER NOT NULL, submitter TEXT NOT NULL REFERENCES users(user_id),
            run_membership TEXT NOT NULL, approval_membership TEXT
        );
        CREATE INDEX IF NOT EXISTS team_day ON team_ledger(workspace_id,utc_day);
        CREATE TABLE IF NOT EXISTS team_events(
            event_id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL REFERENCES teams(workspace_id),
            created_at REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
            target TEXT NOT NULL, detail TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS team_history
                ON team_events(workspace_id,created_at DESC);
    """)


def resolve(db, user_id: str, workspace_id: str | None) -> Principal:
    """A team selector never grants access by itself, including to server admins."""
    row = db.execute(
        "SELECT u.user_id,u.username,u.workspace_id,u.is_admin,"
        "s.workspace_id AS service_space,s.expires_at AS service_expiry "
        "FROM users u LEFT JOIN team_services s ON s.user_id=u.user_id "
        "WHERE u.user_id=? AND u.disabled=0",
        (user_id,),
    ).fetchone()
    if not row:
        raise AuthenticationError
    service = row["service_space"]
    if service is not None:
        now = time()
        if (
            row["service_expiry"] <= now
            or not db.execute(
                "SELECT 1 FROM sessions WHERE user_id=? AND expires_at>?",
                (user_id, now),
            ).fetchone()
        ):
            raise AuthenticationError
        if workspace_id is not None and workspace_id != service:
            raise WorkspaceDenied
        workspace_id = service
    elif workspace_id is None or workspace_id == row["workspace_id"]:
        return _principal(row)

    member = db.execute(
        "SELECT role,membership_id FROM team_members WHERE user_id=? AND "
        "workspace_id=?",
        (user_id, workspace_id),
    ).fetchone()
    if not member or (service is not None and member["role"] != "runner"):
        raise WorkspaceDenied
    return Principal(
        user_id,
        row["username"],
        workspace_id,
        False,
        member["role"],
        member["membership_id"],
        service is not None,
    )


_READ = frozenset(
    {
        "team.list",
        "agent.list",
        "artifact.list",
        "artifact.get",
        "job.list",
        "job.get",
        "job.events",
        "job.audit",
    }
)
_MANAGE = frozenset(
    {
        "team.members",
        "team.set_member",
        "team.remove",
        "team.transfer_job",
        "team.service_create",
        "team.service_revoke",
        "team.audit",
    }
)


def require(user: Principal | None, method: str) -> None:
    """Explicit team allowlist. New personal RPCs stay private by default."""
    if user:
        if method == "team.list" or (method == "team.create" and not user.is_service):
            return
        if user.role == "private":
            if not method.startswith("team."):
                return
        elif (
            method in _READ
            or (method == "job.submit" and user.role in ("owner", "runner"))
            or (method == "job.cancel" and user.role in ("owner", "admin", "runner"))
            or (method == "job.decide" and user.role in ("owner", "approver"))
            or (method in _MANAGE and user.role in ("owner", "admin"))
            or (method in ("team.transfer", "team.quota") and user.role == "owner")
        ):
            return
    raise JsonRpcError(INVALID_STATE, "workspace permission denied")


def authorize_job(db, user: Principal, method: str) -> None:
    try:
        current = resolve(db, user.user_id, user.workspace_id)
    except AuthenticationError:
        raise JsonRpcError(INVALID_STATE, "workspace unavailable") from None
    if current != user:
        raise JsonRpcError(INVALID_STATE, "workspace membership changed")
    require(current, method)


def active_authority(
    db, user_id: str, workspace_id: str, job_id: str | None, method: str
) -> Principal | None:
    """Re-check durable grants. Leaving and rejoining never revives old work."""
    try:
        actor = resolve(db, user_id, workspace_id)
        require(actor, method)
    except (AuthenticationError, JsonRpcError):
        return None
    if actor.role != "private" and job_id is not None:
        row = db.execute(
            "SELECT run_membership,approval_membership FROM team_ledger "
            "WHERE workspace_id=? AND job_id=?",
            (workspace_id, job_id),
        ).fetchone()
        key = "run_membership" if method == "job.submit" else "approval_membership"
        if not row or row[key] != actor.membership_id:
            return None
    return actor


def charge(db, user: Principal, job_id: str) -> None:
    """One entry per newly accepted job, after the journal deduplication check."""
    if user.role == "private":
        return
    # Serialize the quota check with changes to this team's budget, also on PG.
    quota = db.execute(
        "UPDATE teams SET quota=quota WHERE workspace_id=? RETURNING quota",
        (user.workspace_id,),
    ).fetchone()["quota"]
    day = int(time()) // 86400
    used = db.execute(
        "SELECT COUNT(*) AS used FROM team_ledger WHERE workspace_id=? AND utc_day=?",
        (user.workspace_id, day),
    ).fetchone()["used"]
    if used >= quota:
        raise JsonRpcError(INVALID_STATE, "team daily quota exhausted")
    db.execute(
        "INSERT INTO team_ledger(job_id,workspace_id,utc_day,submitter,run_membership) "
        "VALUES(?,?,?,?,?)",
        (job_id, user.workspace_id, day, user.user_id, user.membership_id),
    )


def record_decision(db, user: Principal, job_id: str) -> None:
    if user.role != "private":
        updated = db.execute(
            "UPDATE team_ledger SET approval_membership=? "
            "WHERE job_id=? AND workspace_id=? AND approval_membership IS NULL",
            (user.membership_id, job_id, user.workspace_id),
        )
        if updated.rowcount != 1:
            raise JsonRpcError(INVALID_STATE, "job authorization unavailable")


def register(dispatcher) -> None:
    from .teams_admin import register as register_admin

    register_admin(dispatcher)
