"""本机常用资料。字段名可枚举，值由当前 Windows 用户逐项加密。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Protocol

_LIMITS = {
    "姓名": 100,
    "称呼": 100,
    "手机": 40,
    "邮箱": 254,
    "城市": 100,
    "地址": 500,
    "邮编": 32,
    "单位": 200,
    "职业": 200,
    "学校": 200,
}
PROFILE_FIELDS: tuple[str, ...] = tuple(_LIMITS)
_UNAVAILABLE = "常用资料不可用，请检查当前 Windows 账户与本地存储。"
_INVALID = "资料参数无效，请检查字段名、内容、长度和版本。"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS profile_revisions (
    owner BLOB PRIMARY KEY,
    revision INTEGER NOT NULL CHECK (revision >= 0)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS profile_fields (
    owner BLOB NOT NULL REFERENCES profile_revisions(owner),
    field TEXT NOT NULL,
    encrypted BLOB NOT NULL,
    PRIMARY KEY (owner, field)
) WITHOUT ROWID;
"""


class ProfileError(Exception):
    """资料不可用。异常消息不得包含字段内容。"""


class ProfileInputError(ProfileError):
    """拒绝无效输入。"""


class ProfileConflict(ProfileError):
    """客户端编辑基于过期版本。"""


class _Cipher(Protocol):
    owner: str

    def protect(self, data: bytes, entropy: bytes) -> bytes: ...
    def unprotect(self, data: bytes, entropy: bytes) -> bytes: ...


class _WindowsDPAPI:
    """通过进程令牌取得 SID，不使用用户名、环境变量或客户端身份。"""

    def __init__(self) -> None:
        if os.name != "nt":
            raise ProfileError(_UNAVAILABLE)
        import win32api
        import win32con
        import win32crypt
        import win32security

        token = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
        )
        try:
            sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
            self.owner = win32security.ConvertSidToStringSid(sid)
        finally:
            token.Close()
        self._dpapi = win32crypt

    def protect(self, data: bytes, entropy: bytes) -> bytes:
        # CRYPTPROTECT_UI_FORBIDDEN，保持默认的当前用户作用域。
        return self._dpapi.CryptProtectData(
            data, "TaskMind profile v1", entropy, None, None, 1
        )

    def unprotect(self, data: bytes, entropy: bytes) -> bytes:
        return self._dpapi.CryptUnprotectData(data, entropy, None, None, 1)[1]


def _fields(fields: Sequence[str]) -> tuple[str, ...]:
    if not isinstance(fields, (tuple, list)) or not 1 <= len(fields) <= len(_LIMITS):
        raise ProfileInputError(_INVALID)
    if any(type(field) is not str or field not in _LIMITS for field in fields):
        raise ProfileInputError(_INVALID)
    if len(set(fields)) != len(fields):
        raise ProfileInputError(_INVALID)
    return tuple(fields)


def _value(field: str, value: str) -> str:
    if (
        type(value) is not str
        or len(value) > _LIMITS[field]
        or not value.strip()
        or any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in value)
    ):
        raise ProfileInputError(_INVALID)
    return value.strip()


class ProfileStore:
    """每次操作单独建连。仅显式测试注入可替换系统密码器。"""

    def __init__(self, database: Path, *, cipher: _Cipher | None = None) -> None:
        self.database = Path(database)
        self._cipher = cipher
        self._owner: bytes | None = None

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize)

    def _initialize(self) -> None:
        self._owner = None
        try:
            cipher = self._cipher if self._cipher is not None else _WindowsDPAPI()
            self.database = self.database.expanduser().resolve()
            library = os.path.normcase(self.database)
            identity = f"TaskMind/profile/v1\0{cipher.owner}\0{library}"
            owner = hashlib.sha256(identity.encode()).digest()
            probe = cipher.protect(b"ready", owner)
            if probe == b"ready" or cipher.unprotect(probe, owner) != b"ready":
                raise ProfileError(_UNAVAILABLE)
            self.database.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.database)) as db:
                db.executescript(_SCHEMA)
            self._cipher = cipher
            self._owner = owner
        except Exception:
            raise ProfileError(_UNAVAILABLE) from None

    @contextmanager
    def _transaction(
        self, *, write: bool = False
    ) -> Iterator[tuple[sqlite3.Connection, bytes, _Cipher, int]]:
        if self._owner is None or self._cipher is None:
            raise ProfileError(_UNAVAILABLE)
        owner = self._owner
        try:
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                row = db.execute(
                    "SELECT revision FROM profile_revisions WHERE owner=?", (owner,)
                ).fetchone()
                yield db, owner, self._cipher, row[0] if row else 0
        except ProfileError:
            raise
        except Exception:
            # DPAPI、SQLite 和编解码错误可能包含参数或文件路径。
            raise ProfileError(_UNAVAILABLE) from None

    @staticmethod
    def _names(db: sqlite3.Connection, owner: bytes) -> tuple[str, ...]:
        rows = db.execute("SELECT field FROM profile_fields WHERE owner=?", (owner,))
        known = {row[0] for row in rows}
        return tuple(field for field in PROFILE_FIELDS if field in known)

    async def list_fields(self) -> tuple[int, tuple[str, ...]]:
        return await asyncio.to_thread(self._list_fields)

    def _list_fields(self) -> tuple[int, tuple[str, ...]]:
        with self._transaction() as (db, owner, _, revision):
            return revision, self._names(db, owner)

    async def read(self, fields: Sequence[str]) -> tuple[int, dict[str, str]]:
        return await asyncio.to_thread(self._read, _fields(fields))

    def _read(self, fields: tuple[str, ...]) -> tuple[int, dict[str, str]]:
        with self._transaction() as (db, owner, cipher, revision):
            values = {}
            for field in fields:
                row = db.execute(
                    "SELECT encrypted FROM profile_fields WHERE owner=? AND field=?",
                    (owner, field),
                ).fetchone()
                if row is not None:
                    raw = cipher.unprotect(row[0], owner + field.encode())
                    values[field] = _value(field, raw.decode())
            return revision, values

    async def update(
        self,
        changes: dict[str, str | None],
        *,
        expected_revision: int,
        still_connected: Callable[[], bool] | None = None,
    ) -> tuple[int, tuple[str, ...]]:
        if (
            type(expected_revision) is not int
            or not 0 <= expected_revision < 2**63 - 1
            or not isinstance(changes, dict)
        ):
            raise ProfileInputError(_INVALID)
        fields = _fields(tuple(changes))
        clean = {
            k: None if changes[k] is None else _value(k, changes[k]) for k in fields
        }
        return await asyncio.to_thread(
            self._update, clean, expected_revision, still_connected
        )

    def _update(
        self,
        changes: dict[str, str | None],
        expected: int,
        still_connected: Callable[[], bool] | None,
    ) -> tuple[int, tuple[str, ...]]:
        with self._transaction(write=True) as (db, owner, cipher, revision):
            if expected != revision:
                raise ProfileConflict("资料已变更，请刷新后重试。")
            db.execute(
                "INSERT INTO profile_revisions(owner,revision) VALUES (?,?) "
                "ON CONFLICT(owner) DO UPDATE SET revision=excluded.revision",
                (owner, revision + 1),
            )
            for field, value in changes.items():
                if value is None:
                    db.execute(
                        "DELETE FROM profile_fields WHERE owner=? AND field=?",
                        (owner, field),
                    )
                else:
                    encrypted = cipher.protect(value.encode(), owner + field.encode())
                    db.execute(
                        "INSERT INTO profile_fields(owner,field,encrypted) "
                        "VALUES(?,?,?) ON CONFLICT(owner,field) "
                        "DO UPDATE SET encrypted=excluded.encrypted",
                        (owner, field, encrypted),
                    )
            names = self._names(db, owner)
            # 断连可能发生在等待数据库写锁或系统密码器期间。
            if still_connected is not None and not still_connected():
                raise ProfileError("桌面会话已断开。")
            return revision + 1, names
