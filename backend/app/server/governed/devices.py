"""Private device grants for pinned text input and exclusive local delivery."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import time
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.server.rpc import (
    INVALID_STATE,
    JsonRpcError,
    RpcContext,
    RpcDispatcher,
    RpcErrorCode,
)

from .database import attach_device, connect
from .paths import check_database
from .workspace import GovernedWorkspace

MAX_BYTES = 8192
MAX_SAVE = 8 * 1024 * 1024
MAX_TTL = 3600
_Id = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_Label = Annotated[str, Field(pattern=r"^[\w .()-]{1,60}$")]


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Pair(_Params):
    device_name: _Label
    label: _Label
    expires_at: int
    version: _Digest
    operation: Literal["read", "save"] = "read"
    mode: Literal["once", "until"] = "once"
    sha256: _Digest | None = None
    key_digest: _Digest


class _Grant(_Params):
    grant_id: _Id


class _Save(_Grant):
    artifact_id: _Id


class _History(_Grant):
    pass


class _Poll(_Grant):
    key: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)


class _Claim(_Poll):
    request_id: _Id
    claim_id: _Id


class _Reply(_Claim):
    version: _Digest
    text: str | None = Field(default=None, max_length=MAX_BYTES, repr=False)
    deny: Literal["changed", "unavailable", "declined"] | None = None


class _Saved(_Claim):
    artifact_id: _Id
    sha256: _Digest
    version: _Digest
    deny: Literal["unavailable", "declined"] | None = None


def _upgrade(db: sqlite3.Connection, *, attached: bool = False) -> None:
    prefix = "device." if attached else ""
    columns = {r["name"] for r in db.execute(f"PRAGMA {prefix}table_info(grants)")}
    for name, declaration in (
        ("operation", "TEXT NOT NULL DEFAULT 'read'"),
        ("mode", "TEXT NOT NULL DEFAULT 'once'"),
        ("parent_id", "TEXT"),
        ("artifact_id", "TEXT"),
        ("artifact_digest", "TEXT"),
        ("source_job", "TEXT"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE {prefix}grants ADD COLUMN {name} {declaration}")


@contextmanager
def _transaction(root: Path) -> Iterator[sqlite3.Connection]:
    path = root / "devices.sqlite3"
    check_database(path)
    db = connect(path)
    try:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS grants (
                    grant_id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                    key_digest TEXT UNIQUE,
                    device_name TEXT, label TEXT, version TEXT, sha256 TEXT,
                    expires_at INTEGER, state TEXT, job_id TEXT UNIQUE,
                    deadline INTEGER,
                    request_id TEXT, claim_id TEXT, received_at INTEGER, content TEXT,
                    denial TEXT
                )
            """)
            _upgrade(db)
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS one_device_request
                ON grants(parent_id) WHERE state='waiting' AND parent_id IS NOT NULL
            """)
            db.execute(
                """
                UPDATE grants SET state='expired', content=NULL
                WHERE state IN ('available','waiting')
                AND COALESCE(deadline, expires_at) <= ?
            """,
                (int(time()),),
            )
            db.execute(
                """
                UPDATE grants SET content=NULL
                WHERE content IS NOT NULL AND deadline <= ?
            """,
                (int(time()),),
            )
            yield db
    finally:
        db.close()


def _find(db: sqlite3.Connection, grant_id: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM grants WHERE grant_id=?", (grant_id,)).fetchone()
    if row is None:
        raise ValueError("grant unavailable")
    return row


def _public(row: sqlite3.Row) -> dict[str, Any]:
    fields = (
        "grant_id",
        "device_name",
        "label",
        "version",
        "state",
        "expires_at",
        "job_id",
        "deadline",
        "operation",
        "mode",
        "artifact_id",
    )
    receipt = None
    if row["received_at"] is not None:
        receipt = {
            k: row[k] for k in ("request_id", "sha256", "received_at", "version")
        }
        if row["operation"] == "save":
            receipt["sha256"] = row["artifact_digest"]
    return {
        **{k: row[k] for k in fields},
        "job_id": row["source_job"] or row["job_id"],
        "grant_id": row["parent_id"] or row["grant_id"],
        "receipt": receipt,
        "denial": row["denial"],
    }


def _revoke(db: sqlite3.Connection, grant_id: str) -> None:
    db.execute(
        """
        UPDATE grants SET state='revoked', content=NULL
        WHERE (grant_id=? OR parent_id=?)
        AND state IN ('available','waiting','delivered')
    """,
        (grant_id, grant_id),
    )


def _reserve(db, owner, grant_id, job_id, run_at, deadline, *, attached=False):
    """Only a timed read can issue distinct, sequential child requests."""
    table = "device.grants" if attached else "grants"
    row = db.execute(
        f"SELECT * FROM {table} WHERE grant_id=? AND owner=? AND parent_id IS NULL",
        (grant_id, owner),
    ).fetchone()
    now = int(time())
    if (
        not row
        or row["operation"] != "read"
        or row["state"] != "available"
        or row["expires_at"] <= max(now, run_at)
        or deadline <= now
    ):
        raise ValueError("device grant unavailable")
    deadline = min(deadline, row["expires_at"])
    if row["mode"] == "until":
        child = uuid4().hex
        changed = db.execute(
            f"""
            INSERT INTO {table}(grant_id,owner,key_digest,device_name,label,
                version,sha256,expires_at,state,job_id,deadline,parent_id,mode)
            SELECT ?,owner,?,device_name,label,version,sha256,expires_at,
                'waiting',?,?,grant_id,mode FROM {table}
            WHERE grant_id=? AND state='available'
            ON CONFLICT DO NOTHING
            """,
            (child, secrets.token_hex(32), job_id, deadline, grant_id),
        )
    else:
        child = grant_id
        changed = db.execute(
            f"""
            UPDATE {table} SET job_id=?, deadline=?, state='waiting'
            WHERE grant_id=? AND state='available' AND job_id IS NULL
            """,
            (job_id, deadline, grant_id),
        )
    if changed.rowcount != 1:
        raise ValueError("device grant unavailable")
    return child


def bind_job(
    db: sqlite3.Connection,
    root: Path,
    owner: str,
    grant_id: str,
    job_id: str,
    run_at: int,
) -> None:
    deadline = run_at + 3600
    if not attach_device(db, root):
        raise ValueError("device grant unavailable")
    _upgrade(db, attached=True)
    _reserve(db, owner, grant_id, job_id, run_at, deadline, attached=True)


def cancel_job(
    db: sqlite3.Connection, root: Path, owner: str, grant_id: str, job_id: str
) -> None:
    if attach_device(db, root):
        _upgrade(db, attached=True)
        db.execute(
            """
            UPDATE device.grants SET state='revoked', content=NULL
            WHERE owner=? AND (grant_id=? OR parent_id=?) AND job_id=?
            AND state IN ('available','waiting','delivered')
            """,
            (owner, grant_id, grant_id, job_id),
        )


def _schedule(
    root: Path, grant_id: str, job_id: str, deadline: int, *, dispatch: bool
) -> str | None:
    with _transaction(root) as db:
        row = _find(db, grant_id)
        now = int(time())
        if (
            not job_id
            or deadline <= now
            or row["expires_at"] <= now
            or row["operation"] != "read"
            or row["parent_id"]
        ):
            raise ValueError("device request expired")
        if row["mode"] == "until":
            prior = db.execute(
                "SELECT * FROM grants WHERE parent_id=? AND job_id=?",
                (grant_id, job_id),
            ).fetchone()
            if prior:
                row = prior
        if row["job_id"] is None:
            try:
                effective = _reserve(db, row["owner"], grant_id, job_id, now, deadline)
                row = _find(db, effective)
            except sqlite3.IntegrityError:
                raise ValueError("job already has a device grant") from None
        elif row["job_id"] != job_id:
            raise ValueError("device grant already reserved")
        elif row["state"] == "delivered" and row["content"] is not None:
            return row["content"] if dispatch else None
        elif row["state"] != "waiting":
            raise ValueError("device input denied, expired or revoked")
        if dispatch and row["request_id"] is None:
            db.execute(
                "UPDATE grants SET request_id=? WHERE grant_id=?",
                (uuid4().hex, row["grant_id"]),
            )
        return None


async def reserve_input(
    space: GovernedWorkspace, grant_id: str, job_id: str, deadline: int
) -> None:
    """Bind a job without giving the device any work before its scheduled time."""
    await asyncio.to_thread(
        _schedule, space.root, grant_id, job_id, deadline, dispatch=False
    )


async def request_input(
    space: GovernedWorkspace, grant_id: str, job_id: str, deadline: int
) -> str | None:
    return await asyncio.to_thread(
        _schedule, space.root, grant_id, job_id, deadline, dispatch=True
    )


async def cancel_input(space: GovernedWorkspace, grant_id: str, job_id: str) -> None:
    def cancel():
        with _transaction(space.root) as db:
            row = db.execute(
                "SELECT grant_id FROM grants "
                "WHERE (grant_id=? OR parent_id=?) AND job_id=?",
                (grant_id, grant_id, job_id),
            ).fetchone()
            if row:
                _revoke(db, row["grant_id"])

    await asyncio.to_thread(cancel)


def _pair(db: sqlite3.Connection, owner: str, params: _Pair) -> dict:
    if not (0 < params.expires_at - int(time()) <= MAX_TTL):
        raise ValueError("invalid device expiry")
    if not params.device_name.strip() or not params.label.strip():
        raise ValueError("invalid label")
    if (params.operation == "read" and not params.sha256) or (
        params.operation == "save" and (params.sha256 or params.mode != "once")
    ):
        raise ValueError("invalid pairing")
    # If the first response was lost the device can retry with the same key.
    db.execute(
        """
        INSERT INTO grants(grant_id,owner,key_digest,device_name,label,version,
           sha256,expires_at,operation,mode,state)
        VALUES (?,?,?,?,?,?,?,?,?,?,'available')
        ON CONFLICT(key_digest) DO NOTHING
    """,
        (
            uuid4().hex,
            owner,
            params.key_digest,
            params.device_name,
            params.label,
            params.version,
            params.sha256,
            params.expires_at,
            params.operation,
            params.mode,
        ),
    )
    row = db.execute(
        "SELECT * FROM grants WHERE key_digest=?", (params.key_digest,)
    ).fetchone()
    if row["owner"] != owner or any(
        row[k] != v for k, v in params.model_dump().items()
    ):
        raise ValueError("different pairing")
    return {"grant": _public(row)}


def _pending(db, row):
    if row["mode"] == "until" and row["state"] == "available":
        return (
            db.execute(
                "SELECT * FROM grants WHERE parent_id=? AND state='waiting'",
                (row["grant_id"],),
            ).fetchone()
            or row
        )
    return row


def _device(db: sqlite3.Connection, row: sqlite3.Row, params: _Poll) -> dict:
    digest = hashlib.sha256(params.key.encode()).hexdigest()
    # Offline migrations deliberately discard old device credentials.
    if not row["key_digest"] or not secrets.compare_digest(row["key_digest"], digest):
        raise ValueError("device unavailable")
    if not isinstance(params, _Claim):
        row = _pending(db, row)
        request = None
        if row["state"] == "waiting" and row["request_id"]:
            request = {
                k: row[k] for k in ("request_id", "job_id", "deadline", "version")
            }
            if row["operation"] == "save":
                request.update(
                    artifact_id=row["artifact_id"],
                    sha256=row["artifact_digest"],
                    job_id=row["source_job"],
                )
        return {"state": row["state"], "request": request}

    if row["mode"] == "until":
        if row["state"] != "available" and not (
            isinstance(params, _Reply) and params.deny
        ):
            raise ValueError("device unavailable")
        row = db.execute(
            "SELECT * FROM grants WHERE parent_id=? AND request_id=?",
            (params.grant_id, params.request_id),
        ).fetchone()
    if (
        not row
        or row["request_id"] != params.request_id
        or row["claim_id"] not in (None, params.claim_id)
        or row["state"] not in ("waiting", "delivered", "denied")
        or int(time()) >= row["deadline"]
    ):
        raise ValueError("device request closed")
    grant = row["grant_id"]
    if not isinstance(params, (_Reply, _Saved)):
        if row["state"] != "waiting":
            raise ValueError("device request closed")
        claimed = db.execute(
            "UPDATE grants SET claim_id=? WHERE grant_id=? AND state='waiting' "
            "AND (claim_id IS NULL OR claim_id=?)",
            (params.claim_id, grant, params.claim_id),
        )
        if claimed.rowcount != 1:
            raise ValueError("different claim")
        return {"deadline": row["deadline"]}

    if not row["claim_id"] or params.version != row["version"]:
        raise ValueError("unclaimed or wrong version")
    text = None
    if isinstance(params, _Saved):
        if (
            row["operation"] != "save"
            or row["artifact_id"] != params.artifact_id
            or row["artifact_digest"] != params.sha256
        ):
            raise ValueError("different delivery")
    else:
        text = params.text
        if row["operation"] != "read" or (params.deny and text is not None):
            raise ValueError("wrong operation")
        if not params.deny:
            raw = (text or "").encode("utf-8")
            if (
                not raw.strip()
                or len(raw) > MAX_BYTES
                or b"\0" in raw
                or hashlib.sha256(raw).hexdigest() != row["sha256"]
            ):
                raise ValueError("different text")
    state = "denied" if params.deny else "delivered"
    if row["state"] == "waiting":
        now = int(time())
        updated = db.execute(
            "UPDATE grants SET state=?,content=?,denial=?,received_at=? "
            "WHERE grant_id=? AND state='waiting' AND deadline>?",
            (state, text, params.deny, None if params.deny else now, grant, now),
        )
        if updated.rowcount != 1:
            raise ValueError("device request closed")
        if params.deny and row["parent_id"]:
            # A rejected or changed source ends the local reader. Keep the
            # completed requests and receipts but stop advertising this grant.
            db.execute(
                "UPDATE grants SET state='revoked' WHERE grant_id=?",
                (row["parent_id"],),
            )
    elif (
        row["state"] != state or row["content"] != text or row["denial"] != params.deny
    ):
        raise ValueError("different receipt")
    return {"grant": _public(_find(db, grant))}


async def _artifact(space: GovernedWorkspace, artifact_id: str):
    service = space.artifact_service
    item = await service.store.get(artifact_id)
    if not item or item.size_bytes is None or item.size_bytes > MAX_SAVE:
        raise ValueError("artifact unavailable")
    snapshot = await asyncio.to_thread(service.read_managed, item)
    if snapshot.size_bytes > MAX_SAVE:
        raise ValueError("artifact unavailable")
    return snapshot.sha256, item.task_id


def _offer(db, row, artifact_id, artifact):
    sha256, source_job = artifact
    grant = row["grant_id"]
    if row["operation"] != "save":
        raise ValueError("wrong operation")
    if row["state"] == "available":
        updated = db.execute(
            "UPDATE grants SET request_id=?,artifact_id=?,artifact_digest=?,"
            "source_job=?,"
            "deadline=expires_at,state='waiting' WHERE grant_id=? "
            "AND state='available' AND expires_at>?",
            (uuid4().hex, artifact_id, sha256, source_job, grant, int(time())),
        )
        if updated.rowcount != 1:
            raise ValueError("grant unavailable")
    elif row["artifact_id"] != artifact_id or row["artifact_digest"] != sha256:
        raise ValueError("different delivery")
    return {"grant": _public(_find(db, grant))}


def _action(root: Path, owner: str, params: _Params, artifact=None) -> dict:
    with _transaction(root) as db:
        if isinstance(params, _Pair):
            return _pair(db, owner, params)
        if not isinstance(params, _Grant):
            rows = db.execute(
                "SELECT * FROM grants WHERE owner=? AND parent_id IS NULL "
                "ORDER BY expires_at DESC,grant_id LIMIT 100",
                (owner,),
            ).fetchall()
            return {"grants": [_public(_pending(db, row)) for row in rows]}
        row = _find(db, params.grant_id)
        if row["owner"] != owner or row["parent_id"]:
            raise ValueError("grant unavailable")
        if isinstance(params, _Poll):
            return _device(db, row, params)
        if isinstance(params, _Save):
            return _offer(db, row, params.artifact_id, artifact)
        if isinstance(params, _History):
            rows = db.execute(
                "SELECT * FROM grants WHERE owner=? AND (grant_id=? OR parent_id=?) "
                "AND request_id IS NOT NULL "
                "ORDER BY deadline DESC, request_id LIMIT 100",
                (owner, params.grant_id, params.grant_id),
            )
            return {"requests": [_public(record) for record in rows]}
        _revoke(db, params.grant_id)
        return {"grant": _public(_find(db, params.grant_id))}


def register(dispatcher: RpcDispatcher) -> None:
    def handler(schema: type[_Params]):
        async def call(params: dict[str, Any], ctx: RpcContext):
            if not ctx.principal or ctx.request_id is None:
                raise JsonRpcError(INVALID_STATE, "account session required")
            try:
                request = schema.model_validate(params)
            except ValidationError:
                raise JsonRpcError(
                    RpcErrorCode.INVALID_PARAMS, "invalid device request"
                ) from None
            try:
                artifact = None
                if isinstance(request, _Save):
                    artifact = await _artifact(ctx.application, request.artifact_id)
                    if not await ctx.connection.session.active():
                        raise ValueError("session expired")
                return await asyncio.to_thread(
                    _action,
                    ctx.application.root,
                    ctx.principal.user_id,
                    request,
                    artifact,
                )
            except (ValueError, OSError):
                raise JsonRpcError(
                    INVALID_STATE, "device request unavailable"
                ) from None

        return call

    for name, schema in (
        ("pair", _Pair),
        ("list", _Params),
        ("revoke", _Grant),
        ("save", _Save),
        ("saved", _Saved),
        ("history", _History),
        ("poll", _Poll),
        ("claim", _Claim),
        ("reply", _Reply),
    ):
        dispatcher.register(f"device.{name}", handler(schema))
