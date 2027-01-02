"""Authenticated RPCs for workspace membership, service credentials and usage."""

from __future__ import annotations

import asyncio
import secrets
from time import time
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.server.rpc import INVALID_STATE, JsonRpcError, RpcErrorCode

from .identity import AuthenticationError, _digest, _username
from .teams import require, resolve


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


_Quota = Annotated[int, Field(ge=0, le=2**31 - 1)]
_Id = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class _Named(_Args):
    name: str = Field(min_length=1, max_length=64)

    @field_validator("name", "organization", check_fields=False)
    @classmethod
    def clean(cls, value):
        if not value or not value.strip() or not value.isprintable():
            raise ValueError
        return value.strip()


class _Create(_Named):
    organization: str | None = Field(default=None, min_length=1, max_length=64)
    organization_id: _Id | None = None
    quota: _Quota = 1000


class _Service(_Named):
    name: str = Field(min_length=1, max_length=48)
    ttl_seconds: int = Field(default=86400, ge=60, le=2592000)


class _QuotaChange(_Args):
    quota: _Quota


class _Target(_Args):
    username: str = Field(min_length=1, max_length=64)

    @field_validator("username")
    @classmethod
    def normalize(cls, value):
        return value if value.startswith("@") else _username(value)


class _Member(_Target):
    role: Literal["admin", "runner", "approver", "viewer"]


class _Job(_Target):
    job_id: _Id


class _Audit(_Args):
    limit: int = Field(default=100, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=2**31 - 1)


def _denied():
    return JsonRpcError(INVALID_STATE, "team action unavailable")


def _event(db, user, action, target, detail="", *, space=None):
    db.execute(
        "INSERT INTO team_events(event_id,workspace_id,created_at,actor,action,"
        "target,detail) "
        "VALUES(?,?,?,?,?,?,?)",
        (
            uuid4().hex,
            space or user.workspace_id,
            time(),
            user.username,
            action,
            target,
            detail,
        ),
    )


def _summary(db, user_id, workspace_id=None):
    sql = (
        "SELECT t.workspace_id,t.name,t.organization_id,o.name AS "
        "organization,m.role,t.quota,"
        "(SELECT COUNT(*) FROM team_ledger l WHERE l.workspace_id=t.workspace_id "
        "AND l.utc_day=?) AS used "
        "FROM team_members m JOIN teams t ON t.workspace_id=m.workspace_id "
        "JOIN team_organizations o ON o.organization_id=t.organization_id "
        "WHERE m.user_id=?"
    )
    params = [int(time()) // 86400, user_id]
    if workspace_id is not None:
        sql += " AND t.workspace_id=?"
        params.append(workspace_id)
    return [
        dict(row) for row in db.execute(sql + " ORDER BY t.name,t.workspace_id", params)
    ]


def _assign(db, space, user_id, role):
    # A new membership ID fences outstanding jobs, approvals and open sockets.
    db.execute(
        "INSERT INTO team_members(workspace_id,user_id,role,membership_id) "
        "VALUES(?,?,?,?) "
        "ON CONFLICT(workspace_id,user_id) DO UPDATE SET "
        "role=excluded.role,membership_id=excluded.membership_id "
        "WHERE team_members.role<>excluded.role",
        (space, user_id, role, uuid4().hex),
    )


def _create(db, user, args):
    org = args.organization_id
    if org:
        if (
            args.organization
            or not db.execute(
                "SELECT 1 FROM team_organizations WHERE organization_id=? AND "
                "owner_id=?",
                (org, user.user_id),
            ).fetchone()
        ):
            raise _denied()
    else:
        org = uuid4().hex
        db.execute(
            "INSERT INTO team_organizations VALUES(?,?,?)",
            (org, args.organization or args.name, user.user_id),
        )
    space = uuid4().hex
    db.execute("INSERT INTO teams VALUES(?,?,?,?)", (space, args.name, org, args.quota))
    _assign(db, space, user.user_id, "owner")
    _event(db, user, "team.create", args.name, str(args.quota), space=space)
    return {"team": _summary(db, user.user_id, space)[0]}


def _members(db, user):
    rows = db.execute(
        "SELECT u.user_id,u.username,m.role,u.disabled,s.expires_at,"
        "EXISTS (SELECT 1 FROM sessions a WHERE a.user_id=u.user_id AND "
        "a.expires_at>?) AS live "
        "FROM team_members m JOIN users u ON m.user_id=u.user_id "
        "LEFT JOIN team_services s ON s.user_id=u.user_id "
        "WHERE m.workspace_id=? ORDER BY u.name_key",
        (time(), user.workspace_id),
    )
    members = []
    for row in rows:
        service = row["expires_at"] is not None
        members.append(
            {
                "user_id": row["user_id"],
                "username": row["username"],
                "role": row["role"],
                "is_service": service,
                "expires_at": row["expires_at"],
                "disabled": bool(row["disabled"] or (service and not row["live"])),
            }
        )
    return {"members": members}


def _change_member(db, user, method, args):
    space = user.workspace_id
    target = db.execute(
        "SELECT u.user_id,u.username,u.disabled,m.role FROM users u "
        "LEFT JOIN team_members m ON m.user_id=u.user_id AND m.workspace_id=? "
        "WHERE u.name_key=?",
        (space, args.username.casefold()),
    ).fetchone()
    if (
        not target
        or target["user_id"] == user.user_id
        or target["role"] == "owner"
        or args.username.startswith("@")
        or (target["role"] == "admin" and user.role != "owner")
    ):
        raise _denied()
    uid = target["user_id"]
    if method == "team.set_member":
        if target["disabled"] or (args.role == "admin" and user.role != "owner"):
            raise _denied()
        _assign(db, space, uid, args.role)
        detail = args.role
    elif not target["role"]:
        raise _denied()
    elif method == "team.remove":
        db.execute(
            "DELETE FROM team_members WHERE workspace_id=? AND user_id=?", (space, uid)
        )
        detail = target["role"]
    else:
        if target["disabled"]:
            raise _denied()
        _assign(db, space, user.user_id, "admin")
        _assign(db, space, uid, "owner")
        detail = "owner"
    _event(db, user, method, target["username"], detail)


def _service_create(db, user, args):
    space = user.workspace_id
    uid = uuid4().hex
    # '@' cannot be registered or used with password login. The placeholder
    # private workspace is never selected by resolve(), even with an explicit ID.
    username = f"@{args.name}.{uid[:12]}"
    expires = int(time()) + args.ttl_seconds
    token = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO users(user_id,username,name_key,workspace_id,is_admin,salt,rounds,"
        "verifier) "
        "VALUES(?,?,?,?,0,?,1,?)",
        (
            uid,
            username,
            username.casefold(),
            uuid4().hex,
            secrets.token_bytes(16),
            secrets.token_bytes(32),
        ),
    )
    db.execute("INSERT INTO team_services VALUES(?,?,?)", (uid, space, expires))
    db.execute("INSERT INTO sessions VALUES(?,?,?)", (_digest(token), uid, expires))
    _assign(db, space, uid, "runner")
    _event(db, user, "team.service_create", username, str(expires))
    return {
        "user_id": uid,
        "username": username,
        "workspace_id": space,
        "token": token,
        "expires_at": expires,
    }


def _service_revoke(db, user, args):
    row = db.execute(
        "SELECT u.user_id,u.username FROM users u JOIN team_services s ON "
        "s.user_id=u.user_id "
        "JOIN team_members m ON m.user_id=u.user_id AND m.workspace_id=s.workspace_id "
        "WHERE u.name_key=? AND s.workspace_id=?",
        (args.username.casefold(), user.workspace_id),
    ).fetchone()
    if not row:
        raise _denied()
    uid = row["user_id"]
    db.execute("UPDATE users SET disabled=1 WHERE user_id=?", (uid,))
    db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    db.execute(
        "DELETE FROM team_members WHERE user_id=? AND workspace_id=?",
        (uid, user.workspace_id),
    )
    _event(db, user, "team.service_revoke", row["username"])


def _transfer_job(db, user, args):
    space = user.workspace_id
    row = db.execute(
        "SELECT user_id FROM users WHERE name_key=?", (args.username.casefold(),)
    ).fetchone()
    if not row:
        raise _denied()
    try:
        new = resolve(db, row["user_id"], space)
    except AuthenticationError:
        raise _denied() from None
    if new.role not in ("owner", "runner"):
        raise _denied()
    updated = db.execute(
        "UPDATE server_jobs SET user_id=? WHERE id=? AND workspace_id=? "
        "AND status='queued' AND grant_id IS NULL",
        (new.user_id, args.job_id, space),
    )
    if updated.rowcount != 1:
        raise _denied()
    changed = db.execute(
        "UPDATE team_ledger SET run_membership=? WHERE job_id=? AND workspace_id=? "
        "AND run_membership<>?",
        (new.membership_id, args.job_id, space, new.membership_id),
    )
    if changed.rowcount != 1:
        raise _denied()
    db.execute(
        "INSERT INTO job_events(job_id,created_at,status,actor) VALUES(?,?,?,?)",
        (args.job_id, int(time()), "queued", user.user_id),
    )
    _event(db, user, "team.transfer_job", args.job_id, new.username)


def _audit(db, user, args):
    space = user.workspace_id
    events = db.execute(
        "SELECT created_at,action,actor,target,detail FROM team_events WHERE "
        "workspace_id=? "
        "ORDER BY created_at DESC,event_id DESC LIMIT ? OFFSET ?",
        (space, args.limit, args.offset),
    ).fetchall()
    summary = _summary(db, user.user_id, space)[0]
    usage = db.execute(
        "SELECT u.user_id,u.username,j.status,COUNT(*) AS jobs,"
        "COALESCE(SUM(j.tokens),0) AS tokens "
        "FROM team_ledger l JOIN users u ON u.user_id=l.submitter "
        "JOIN server_jobs j ON j.id=l.job_id AND j.workspace_id=l.workspace_id "
        "WHERE l.workspace_id=? AND l.utc_day=? GROUP BY u.user_id,u.username,j.status "
        "ORDER BY u.username,j.status",
        (space, int(time()) // 86400),
    )
    return {
        "events": [dict(row) for row in events],
        "quota": summary["quota"],
        "used": summary["used"],
        "usage": [dict(row) for row in usage],
    }


_READ = {"team.list": _Args, "team.members": _Args, "team.audit": _Audit}
_WRITE = {
    "team.create": _Create,
    "team.set_member": _Member,
    "team.remove": _Target,
    "team.transfer": _Target,
    "team.service_create": _Service,
    "team.service_revoke": _Target,
    "team.transfer_job": _Job,
    "team.quota": _QuotaChange,
}


def _action(session, method, args):
    with session.store.authorized(
        session.token,
        write=method in _WRITE,
        workspace_id=session.principal.workspace_id,
    ) as (db, user):
        if user != session.principal:
            raise _denied()
        require(user, method)
        if method == "team.list":
            return {"teams": _summary(db, user.user_id)}
        if method == "team.members":
            return _members(db, user)
        if method == "team.audit":
            return _audit(db, user, args)
        if method == "team.create":
            return _create(db, user, args)
        if method == "team.service_create":
            return _service_create(db, user, args)
        if method == "team.service_revoke":
            _service_revoke(db, user, args)
        elif method == "team.transfer_job":
            _transfer_job(db, user, args)
        elif method == "team.quota":
            db.execute(
                "UPDATE teams SET quota=? WHERE workspace_id=?",
                (args.quota, user.workspace_id),
            )
            _event(db, user, method, user.workspace_id, str(args.quota))
        else:
            _change_member(db, user, method, args)
        return {"ok": True}


def _handler(method, model):
    async def handle(params, ctx):
        if ctx.request_id is None or ctx.principal is None:
            raise _denied()
        try:
            args = model.model_validate(params)
            return await asyncio.to_thread(
                _action, ctx.connection.session, method, args
            )
        except ValidationError:
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS, "invalid team parameters"
            ) from None
        except AuthenticationError:
            raise _denied() from None

    return handle


def register(dispatcher) -> None:
    for method, model in (_READ | _WRITE).items():
        dispatcher.register(method, _handler(method, model))
