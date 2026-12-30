"""只给本机 Electron 主进程的连接管理权限，Host 重启后轮换。"""

from __future__ import annotations

import hmac
import os
import secrets
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from fastapi import WebSocket


def session_dir() -> Path:
    return (
        Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
        / "TaskMind"
        / "sessions"
    )


@contextmanager
def desktop_token(host: str, port: int) -> Iterator[str | None]:
    if host not in {"127.0.0.1", "localhost"}:
        yield None
        return
    directory = session_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{port}.token"
    token = secrets.token_hex(32)
    with tempfile.NamedTemporaryFile("w", dir=directory, delete=False) as tmp:
        tmp.write(token)
    os.replace(tmp.name, path)
    try:
        yield token
    finally:
        with suppress(OSError):
            if path.read_text("ascii") == token:
                path.unlink()


def verified_session(
    socket: WebSocket, token: str | None, *, approval: bool = False
) -> str | None:
    if not token or not socket.client or socket.client.host not in {"127.0.0.1", "::1"}:
        return None
    origin = socket.headers.get("origin")
    if origin not in {
        "null",
        "file://",
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    }:
        return None
    header = "x-taskmind-approval" if approval else "x-taskmind-desktop"
    provided = socket.headers.get(header, "")
    if not provided.isascii() or not hmac.compare_digest(token, provided):
        return None
    return uuid4().hex
