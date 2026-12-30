"""Install the upstream Windows x64 release into the current user's tools directory."""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from .arapuca import (
    ARCHIVE_SHA256,
    BINARY_SHA256,
    URL,
    VERSION,
    binary_path,
    checked_binary,
)
from .errors import SandboxUnavailableError


def install(archive: bytes) -> Path:
    if hashlib.sha256(archive).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("Arapuca 发布包 SHA-256 不符")
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        data = bundle.read(f"arapuca-{VERSION}/arapuca.exe")
    if hashlib.sha256(data).hexdigest() != BINARY_SHA256:
        raise ValueError("Arapuca 程序 SHA-256 不符")
    target = binary_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        temp = Path(folder) / "arapuca.exe"
        temp.write_bytes(data)
        os.replace(temp, target)
    return checked_binary()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="离线使用官方 Windows x64 ZIP")
    args = parser.parse_args()
    try:
        if args.archive:
            path = install(args.archive.read_bytes())
        else:
            binary_path()
            try:
                path = checked_binary()
            except SandboxUnavailableError:
                with urllib.request.urlopen(URL, timeout=45) as response:
                    path = install(response.read(2 * 1024 * 1024))
    except (ValueError, OSError, SandboxUnavailableError) as exc:
        parser.exit(1, f"{exc}\n可从 {URL} 下载发布包后用 --archive 指定路径。\n")
    print(f"Arapuca {VERSION} SHA-256 OK  {path}")


if __name__ == "__main__":
    main()
