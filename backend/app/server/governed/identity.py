"""Local account registry for the standalone server, separate from desktop state."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import time
from uuid import uuid4

from .database import connect
from .paths import local_path, private_directory

_ROUNDS = 600_000
_LOGIN_LIMIT = 5
_WINDOW = 60
_DUMMY_SALT = secrets.token_bytes(16)


class AuthenticationError(Exception):
    """One external error for invalid, disabled, expired and throttled identities."""

    def __init__(self) -> None:
        super().__init__("认证失败")


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: str
    username: str
    workspace_id: str
    is_admin: bool
    role: str = "private"
    membership_id: str = ""
    is_service: bool = False


def _principal(row: sqlite3.Row) -> Principal:
    return Principal(
        row["user_id"], row["username"], row["workspace_id"], bool(row["is_admin"])
    )


def _username(value: str) -> str:
    if isinstance(value, str) and 1 <= len(value) <= 64:
        name = unicodedata.normalize("NFKC", value)
        if (
            len(name) <= 64
            and name[0].isalnum()
            and all(c.isalnum() or c in "._-" for c in name)
        ):
            return name
    raise ValueError("用户名需以字母或数字开头，限 1 至 64 个字母、数字及 ._-")


def _password(value: str) -> bytes:
    if not isinstance(value, str) or not 12 <= len(value) <= 1024 or not value.strip():
        raise ValueError("密码需为 12 至 1024 个字符，不能全部为空白")
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("密码需使用有效的 Unicode 字符") from None


def _derive(password: bytes, salt: bytes, rounds: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password, salt, rounds)


def _digest(token: str) -> bytes:
    if not isinstance(token, str) or len(token) != 43 or not token.isascii():
        raise AuthenticationError
    return hashlib.sha256(token.encode("ascii")).digest()


class IdentityStore:
    """One connection per operation so callers can use a thread pool."""

    def __init__(self, path: Path, *, ttl_seconds: int = 12 * 3600) -> None:
        if type(ttl_seconds) is not int or ttl_seconds <= 0:
            raise ValueError("会话有效期必须为正整数秒")
        self._ttl = ttl_seconds
        self._path = local_path(path)
        private_directory(self._path.parent, exist_ok=True)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    name_key TEXT NOT NULL UNIQUE,
                    workspace_id TEXT NOT NULL UNIQUE,
                    is_admin INTEGER NOT NULL,
                    disabled INTEGER NOT NULL DEFAULT 0,
                    salt BLOB NOT NULL,
                    rounds INTEGER NOT NULL,
                    verifier BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_digest BLOB PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(user_id),
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
                CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
                CREATE TABLE IF NOT EXISTS login_attempts (
                    name_digest BLOB PRIMARY KEY,
                    attempts INTEGER NOT NULL,
                    expires_at REAL NOT NULL
                );
            """)
            from .teams import initialize

            initialize(db)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = connect(self._path)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def initialized(self) -> bool:
        """A failed setup can leave the schema without a bootstrap account."""
        with self._db() as db:
            row = db.execute("SELECT 1 FROM users WHERE is_admin=1 LIMIT 1")
            return row.fetchone() is not None

    def bootstrap(self, username: str, password: str) -> Principal:
        return self._create(username, password, admin=True)

    def create_user(self, username: str, password: str) -> Principal:
        return self._create(username, password, admin=False)

    def _create(self, username: str, password: str, *, admin: bool) -> Principal:
        name = _username(username)
        salt = secrets.token_bytes(16)
        verifier = _derive(_password(password), salt, _ROUNDS)
        user = Principal(uuid4().hex, name, uuid4().hex, admin)
        with self._db() as db:
            # The bootstrap precondition and insert must serialize across processes.
            db.execute("BEGIN IMMEDIATE")
            initialized = db.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            if admin and initialized:
                raise ValueError("管理员已初始化")
            if not admin and not initialized:
                raise ValueError("请先初始化管理员")
            try:
                db.execute(
                    "INSERT INTO users (user_id, username, name_key, workspace_id, "
                    "is_admin, salt, rounds, verifier) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        user.user_id,
                        name,
                        name.casefold(),
                        user.workspace_id,
                        int(admin),
                        salt,
                        _ROUNDS,
                        verifier,
                    ),
                )
            except sqlite3.IntegrityError:
                raise ValueError("用户名已存在") from None
        return user

    def disable(self, username: str) -> None:
        key = _username(username).casefold()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "UPDATE users SET disabled=1 WHERE name_key=? RETURNING user_id",
                (key,),
            ).fetchone()
            if row is None:
                raise ValueError("找不到用户")
            db.execute("DELETE FROM sessions WHERE user_id=?", (row["user_id"],))

    def _reserve(self, key: str, name_digest: bytes) -> sqlite3.Row | None:
        # Count even pending attempts to bound concurrent password checks. Commit
        # before hashing so a slow verifier holds no SQLite lock.
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time()
            db.execute("DELETE FROM login_attempts WHERE expires_at<=?", (now,))
            reserved = db.execute(
                "INSERT INTO login_attempts VALUES (?,1,?) "
                "ON CONFLICT(name_digest) DO UPDATE SET "
                "attempts=login_attempts.attempts+1 "
                "WHERE login_attempts.attempts<?",
                (name_digest, now + _WINDOW, _LOGIN_LIMIT),
            )
            if not reserved.rowcount:
                raise AuthenticationError
            return db.execute("SELECT * FROM users WHERE name_key=?", (key,)).fetchone()

    def login(self, username: str, password: str) -> tuple[str, Principal]:
        try:
            key = _username(username).casefold()
        except ValueError:
            raise AuthenticationError from None
        name_digest = hashlib.sha256(key.encode()).digest()
        user = self._reserve(key, name_digest)
        try:
            encoded = _password(password)
        except ValueError:
            raise AuthenticationError from None
        # Unknown and disabled accounts also take the slow password path.
        salt = user["salt"] if user else _DUMMY_SALT
        rounds = user["rounds"] if user else _ROUNDS
        candidate = _derive(encoded, salt, rounds)
        expected = user["verifier"] if user else bytes(32)
        valid = secrets.compare_digest(candidate, expected)
        if not valid or user is None or user["disabled"]:
            raise AuthenticationError

        token = secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time()
            db.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
            # Disable may have completed while the password was being verified.
            issued = db.execute(
                "INSERT INTO sessions SELECT ?, user_id, ? FROM users "
                "WHERE user_id=? AND disabled=0",
                (_digest(token), now + self._ttl, user["user_id"]),
            )
            if not issued.rowcount:
                raise AuthenticationError
            db.execute("DELETE FROM login_attempts WHERE name_digest=?", (name_digest,))
        return token, _principal(user)

    def authenticate(self, token: str, workspace_id: str | None = None) -> Principal:
        with self.authorized(token, workspace_id=workspace_id) as (_, user):
            return user

    @contextmanager
    def authorized(
        self, token: str, *, write: bool = False, workspace_id: str | None = None
    ) -> Iterator[tuple[sqlite3.Connection, Principal]]:
        """Check identity inside the same transaction as account-scoped changes."""
        digest = _digest(token)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            from .teams import resolve

            row = db.execute(
                "SELECT sessions.user_id FROM sessions "
                "WHERE token_digest=? AND expires_at>?",
                (digest, time()),
            ).fetchone()
            if not row:
                raise AuthenticationError
            yield db, resolve(db, row["user_id"], workspace_id)

    def execution_owner(
        self, user_id: str, workspace_id: str, job_id: str | None = None
    ) -> Principal | None:
        from .teams import active_authority

        with self._db() as db:
            db.execute("BEGIN")
            return active_authority(db, user_id, workspace_id, job_id, "job.submit")

    def approval_active(self, user_id: str, workspace_id: str, job_id: str) -> bool:
        from .teams import active_authority

        with self._db() as db:
            db.execute("BEGIN")
            return (
                active_authority(db, user_id, workspace_id, job_id, "job.decide")
                is not None
            )

    def logout(self, token: str) -> None:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM sessions WHERE token_digest=?", (_digest(token),))
