"""Pinned Windows engine. Installation is explicit, never part of tool execution."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

from .errors import SandboxUnavailableError

VERSION = "0.2.9"
BINARY_SHA256 = "d061df75927258d6c1e469031c485da787fe2de9411ecc041dfc566835aea9d6"
ARCHIVE_SHA256 = "11baa1942fed545e3ac61ae7fc8fe88c8a002ae6220ba7cd5e82340573aa84dc"
URL = (
    "https://github.com/LeGambiArt/arapuca/releases/download/"
    f"v{VERSION}/arapuca-windows-x86_64.zip"
)
# v0.2.9 prints this informational line on every Windows run. Keep actual
# diagnostics and the child stderr intact.
NETWORK_NOTICE = (
    b"arapuca run: --deny-network: DNS capture is Linux-only; "
    b"network denial on this platform is handled by the native sandbox\n"
)
INSTALL = "python -m app.sandbox.install_arapuca"


def binary_path() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    if sys.platform != "win32" or not root or not Path(root).is_absolute():
        raise SandboxUnavailableError("Arapuca 需要 Windows 和本机 LOCALAPPDATA")
    return Path(root) / "TaskMind" / "engines" / "arapuca" / VERSION / "arapuca.exe"


def checked_binary() -> Path:
    path = binary_path()
    try:
        if not path.is_symlink() and path.stat().st_size == 376320:
            with path.open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() == BINARY_SHA256:
                    return path
    except OSError:
        pass
    raise SandboxUnavailableError(
        f"Arapuca {VERSION} 缺失或校验失败，请在 backend 目录执行 {INSTALL}"
    )
