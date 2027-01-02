"""Device-only consent records and constrained local output. Never accepts RPC paths."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

from .paths import local_path, private_directory, regular_file


def _guard(path: Path) -> None:
    info = local_path(path).lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("expected private directory")
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("expected private permissions")


def persist(directory: Path, value: dict, *, receipt: bool = False) -> None:
    """Store no password or session. Both consent and receipt are write-once."""
    directory = local_path(directory)
    if not receipt:
        private_directory(directory)
    _guard(directory)
    payload = json.dumps(value, ensure_ascii=False).encode()
    if os.name == "nt":
        import win32crypt

        payload = win32crypt.CryptProtectData(payload, None, None, None, None, 1)
    path = directory / ("receipt" if receipt else "pairing")
    with path.open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def restore(directory: Path, *, receipt: bool = False) -> dict:
    directory = local_path(directory)
    _guard(directory)
    path = directory / ("receipt" if receipt else "pairing")
    regular_file(path)
    with path.open("rb") as stream:
        payload = stream.read(16385)
    if len(payload) > 16384:
        raise ValueError("invalid pairing state")
    if os.name == "nt":
        import win32crypt

        try:
            _, payload = win32crypt.CryptUnprotectData(payload, None, None, None, 1)
        except win32crypt.error:
            raise ValueError("unavailable pairing") from None
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise ValueError("invalid pairing state")
    return value


def target_scope(path: Path) -> str:
    """Pin the local choice, including the identity of its containing directory."""
    if os.name == "nt" and (
        path.drive.startswith("\\")
        or ":" in path.name
        or (
            os.path.isreserved(path)
            if hasattr(os.path, "isreserved")
            else path.is_reserved()
        )
    ):
        raise ValueError("local files only")
    local_path(path)
    parent = path.parent.stat()
    if not stat.S_ISDIR(parent.st_mode):
        raise ValueError("invalid directory")
    data = [str(path), parent.st_dev, parent.st_ino]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def new_target(path: Path) -> None:
    target_scope(path)
    if path.suffix.lower() not in (".txt", ".md", ".csv", ".json") or os.path.lexists(
        path
    ):
        raise ValueError("choose an unused text filename")


def write_once(path: Path, scope: str, payload: bytes) -> os.stat_result:
    """Use exclusive creation even if a file appears after the operator's consent."""
    payload.decode("utf-8")
    if b"\0" in payload or target_scope(path) != scope:
        raise ValueError("invalid text or changed destination")
    new_target(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    parent = None
    try:
        if os.name == "posix":
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            if (
                not os.path.samestat(os.fstat(parent), path.parent.lstat())
                or target_scope(path) != scope
            ):
                raise ValueError("directory changed")
            descriptor = os.open(path.name, flags | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        else:
            descriptor = os.open(path, flags, 0o600)
        with os.fdopen(descriptor, "wb") as target:
            opened = os.fstat(target.fileno())
            regular_file(path)
            if target_scope(path) != scope or not os.path.samestat(
                opened, path.lstat()
            ):
                raise ValueError("file changed")
            target.write(payload)
            target.flush()
            os.fsync(target.fileno())
        return opened
    finally:
        if parent is not None:
            os.close(parent)
