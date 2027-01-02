"""One private, short-lived text grant per pairing. No server-supplied paths."""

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

from .paths import check_database
from .workspace import GovernedWorkspace

MAX_BYTES = 8192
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
    sha256: _Digest
    key_digest: _Digest


class _Grant(_Params):
    grant_id: _Id


class _Poll(_Grant):
    key: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)


class _Claim(_Poll):
    request_id: _Id
    claim_id: _Id


class _Reply(_Claim):
    version: _Digest
    text: str | None = Field(default=None, max_length=MAX_BYTES, repr=False)
    deny: Literal["changed", "unavailable", "declined"] | None = None


@contextmanager
def _transaction(root: Path) -> Iterator[sqlite3.Connection]:
    path = root / "devices.sqlite3"
    check_database(path)
    db = sqlite3.connect(path)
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
    )
    receipt = None
    if row["received_at"] is not None:
        receipt = {
            k: row[k] for k in ("request_id", "sha256", "received_at", "version")
        }
    return {**{k: row[k] for k in fields}, "receipt": receipt, "denial": row["denial"]}


def _revoke(db: sqlite3.Connection, grant_id: str) -> None:
    db.execute(
        """
        UPDATE grants SET state='revoked', content=NULL
        WHERE grant_id=? AND state IN ('available','waiting','delivered')
    """,
        (grant_id,),
    )


def _attach(db: sqlite3.Connection, root: Path) -> bool:
    """Join the current job transaction using SQLite's atomic multi-file commit."""
    path = root / "devices.sqlite3"
    check_database(path)
    if not path.is_file():
        return False
    db.execute("ATTACH DATABASE ? AS device", (str(path),))
    # Both databases use on-disk rollback journals. WAL cannot commit changes
    # across databases atomically after a crash.
    for pragma in ("PRAGMA main.journal_mode", "PRAGMA device.journal_mode"):
        if db.execute(pragma).fetchone()[0] not in ("delete", "persist", "truncate"):
            raise ValueError("device and job stores require rollback journals")
    return True


def bind_job(
    db: sqlite3.Connection,
    root: Path,
    owner: str,
    grant_id: str,
    job_id: str,
    run_at: int,
) -> None:
    deadline = run_at + 3600
    now = int(time())
    if deadline <= now or not _attach(db, root):
        raise ValueError("device grant unavailable")
    changed = db.execute(
        """
        UPDATE device.grants SET job_id=?, deadline=min(expires_at, ?), state='waiting'
        WHERE owner=? AND grant_id=? AND state='available' AND job_id IS NULL
        AND expires_at > ?
        """,
        (job_id, deadline, owner, grant_id, max(now, run_at)),
    )
    if changed.rowcount != 1:
        raise ValueError("device grant unavailable")


def cancel_job(
    db: sqlite3.Connection, root: Path, owner: str, grant_id: str, job_id: str
) -> None:
    if _attach(db, root):
        db.execute(
            """
            UPDATE device.grants SET state='revoked', content=NULL
            WHERE owner=? AND grant_id=? AND job_id=?
            AND state IN ('available','waiting','delivered')
            """,
            (owner, grant_id, job_id),
        )


def _schedule(
    root: Path, grant_id: str, job_id: str, deadline: int, *, dispatch: bool
) -> str | None:
    with _transaction(root) as db:
        row = _find(db, grant_id)
        now = int(time())
        if not job_id or deadline <= now or row["expires_at"] <= now:
            raise ValueError("device request expired")
        if row["job_id"] is None:
            if row["state"] != "available":
                raise ValueError("device grant unavailable")
            try:
                db.execute(
                    """
                    UPDATE grants SET job_id=?, deadline=?, state='waiting'
                    WHERE grant_id=?
                """,
                    (job_id, min(deadline, row["expires_at"]), grant_id),
                )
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
                (uuid4().hex, grant_id),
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
            if db.execute(
                "SELECT 1 FROM grants WHERE grant_id=? AND job_id=?", (grant_id, job_id)
            ).fetchone():
                _revoke(db, grant_id)

    await asyncio.to_thread(cancel)


def _pair(db: sqlite3.Connection, owner: str, params: _Pair) -> dict:
    if not (0 < params.expires_at - int(time()) <= MAX_TTL):
        raise ValueError("invalid device expiry")
    if not params.device_name.strip() or not params.label.strip():
        raise ValueError("invalid label")
    # If the first response was lost the device can retry with the same key.
    db.execute(
        """
        INSERT INTO grants(grant_id,owner,key_digest,device_name,label,version,
           sha256,expires_at,state) VALUES (?,?,?,?,?,?,?,?,'available')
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


def _device(db: sqlite3.Connection, row: sqlite3.Row, params: _Poll) -> dict:
    digest = hashlib.sha256(params.key.encode()).hexdigest()
    if not secrets.compare_digest(row["key_digest"], digest):
        raise ValueError("device unavailable")
    if not isinstance(params, _Claim):
        request = None
        if row["state"] == "waiting" and row["request_id"]:
            request = {
                k: row[k] for k in ("request_id", "job_id", "deadline", "version")
            }
        return {"state": row["state"], "request": request}

    if row["request_id"] != params.request_id or row["claim_id"] not in (
        None,
        params.claim_id,
    ):
        raise ValueError("different request")
    if row["state"] == "waiting" and int(time()) < row["deadline"]:
        if not isinstance(params, _Reply):
            db.execute(
                "UPDATE grants SET claim_id=? WHERE grant_id=?",
                (params.claim_id, params.grant_id),
            )
            return {"deadline": row["deadline"]}
        if not row["claim_id"] or params.version != row["version"]:
            raise ValueError("unclaimed or wrong version")
        if params.deny and params.text is None:
            db.execute(
                "UPDATE grants SET state='denied', denial=? WHERE grant_id=?",
                (params.deny, params.grant_id),
            )
        else:
            raw = (params.text or "").encode("utf-8")
            if (
                params.deny
                or not raw.strip()
                or len(raw) > MAX_BYTES
                or b"\0" in raw
                or hashlib.sha256(raw).hexdigest() != row["sha256"]
            ):
                raise ValueError("different text")
            db.execute(
                """
                UPDATE grants SET state='delivered', content=?, received_at=?
                WHERE grant_id=?
            """,
                (params.text, int(time()), params.grant_id),
            )
    elif not (
        isinstance(params, _Reply)
        and row["state"] in ("delivered", "denied")
        and int(time()) < row["deadline"]
        and row["version"] == params.version
        and row["content"] == params.text
        and row["denial"] == params.deny
    ):
        raise ValueError("device request closed")
    return {"grant": _public(_find(db, params.grant_id))}


def _action(root: Path, owner: str, params: _Params) -> dict:
    with _transaction(root) as db:
        if isinstance(params, _Pair):
            return _pair(db, owner, params)
        if not isinstance(params, _Grant):
            rows = db.execute(
                "SELECT * FROM grants WHERE owner=? ORDER BY expires_at DESC LIMIT 100",
                (owner,),
            )
            return {"grants": [_public(row) for row in rows]}
        row = _find(db, params.grant_id)
        if row["owner"] != owner:
            raise ValueError("grant unavailable")
        if isinstance(params, _Poll):
            return _device(db, row, params)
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
                return await asyncio.to_thread(
                    _action, ctx.application.root, ctx.principal.user_id, request
                )
            except ValueError:
                raise JsonRpcError(
                    INVALID_STATE, "device request unavailable"
                ) from None

        return call

    for name, schema in (
        ("pair", _Pair),
        ("list", _Params),
        ("revoke", _Grant),
        ("poll", _Poll),
        ("claim", _Claim),
        ("reply", _Reply),
    ):
        dispatcher.register(f"device.{name}", handler(schema))
