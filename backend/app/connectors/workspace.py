"""核对授权工作区中的单个文件。只查询元数据，不列目录、不打开正文。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Any, NamedTuple

_SAMPLE_SECONDS = 0.2
_PROTECTED = {".env", ".git", ".taskmind", ".ssh", ".aws", ".venv"}
_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.I)
# Windows 8.3 别名可能指向已排除的隐藏配置名称。
_SHORT_ALIAS = re.compile(r"[^. ]{1,6}~[1-9]\d*(?:\.[^. ]{1,3})?")
_UNAVAILABLE = "工作区或目标路径无法安全访问，请检查目录、权限和链接。"


def normalize_target(path: str) -> str:
    """授权与实际检查共用相同的 Windows 兼容路径，保留文件名大小写。"""
    if not isinstance(path, str) or PureWindowsPath(path).anchor:
        raise ValueError("请指定工作区内的相对文件路径。")
    parts = path.replace("\\", "/").split("/")
    if len(parts) > 32 or any(
        not part
        or part.strip() != part
        or part.endswith(".")
        or part.casefold() in _PROTECTED
        or part.casefold().startswith(".env.")
        or _DEVICE.fullmatch(part.partition(".")[0].rstrip())
        or _SHORT_ALIAS.fullmatch(part)
        or len(part.encode("utf-16-le")) > 510
        or any(ord(ch) < 32 or ch in '<>:"|?*' for ch in part)
        for part in parts
    ):
        raise ValueError("文件路径无效或包含受保护的名称。")
    return "/".join(parts)


if os.name == "nt":
    import _winapi
    import ctypes as ct
    import msvcrt

    # Win32 CreateFile 的 OPEN_REPARSE_POINT 只保护最后一段。NtOpenFile
    # 允许以已验证的目录句柄为根，每次只查一个名字，避免重走可被替换的父路径。
    class _UnicodeString(ct.Structure):
        _fields_ = [
            ("Length", ct.c_ushort),
            ("MaximumLength", ct.c_ushort),
            ("Buffer", ct.c_void_p),
        ]

    class _ObjectAttributes(ct.Structure):
        _fields_ = [
            ("Length", ct.c_ulong),
            ("RootDirectory", ct.c_void_p),
            ("ObjectName", ct.c_void_p),
            ("Attributes", ct.c_ulong),
            ("SecurityDescriptor", ct.c_void_p),
            ("SecurityQualityOfService", ct.c_void_p),
        ]

    _nt_open = ct.WinDLL("ntdll").NtOpenFile
    _nt_open.argtypes = (
        ct.POINTER(ct.c_void_p),
        ct.c_ulong,
        ct.POINTER(_ObjectAttributes),
        ct.c_void_p,
        ct.c_ulong,
        ct.c_ulong,
    )
    _nt_open.restype = ct.c_long

    def _open_metadata(parent: int | None, part: str) -> int:
        base = None if parent is None else msvcrt.get_osfhandle(parent)
        buf = ct.create_unicode_buffer("\\??\\" + part if base is None else part)
        length = ct.sizeof(buf)
        if length > 65535:
            raise ValueError("路径过长。")
        name = _UnicodeString(length - 2, length, ct.addressof(buf))
        # OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE (盘符自身是 NT 对象链接)
        attrs = _ObjectAttributes(
            ct.sizeof(_ObjectAttributes),
            base,
            ct.addressof(name),
            0x40 if base is None else 0x1040,
        )
        handle = ct.c_void_p()
        status = _nt_open(
            ct.byref(handle),
            0x80,  # FILE_READ_ATTRIBUTES
            ct.byref(attrs),
            (ct.c_void_p * 2)(),  # IO_STATUS_BLOCK
            3,  # FILE_SHARE_READ | FILE_SHARE_WRITE
            0x00200000 | 0x00400000,  # OPEN_REPARSE_POINT | OPEN_NO_RECALL
        )
        if (status & 0xFFFFFFFF) in {0xC0000034, 0xC000003A, 0xC000000F}:
            raise FileNotFoundError
        if status != 0 or not handle.value:
            raise OSError
        try:
            return msvcrt.open_osfhandle(handle.value, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _winapi.CloseHandle(handle.value)
            raise
else:

    def _open_metadata(parent: int | None, part: str) -> int:
        # Linux O_PATH 对文件只取得路径句柄，FIFO 等特殊文件也不会被打开读取。
        if not hasattr(os, "O_PATH"):
            raise OSError
        return os.open(part, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)


def _step(
    stack: ExitStack, parent: int | None, part: str
) -> tuple[int, os.stat_result]:
    fd = _open_metadata(parent, part)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if (
        not info.st_ino
        or stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0)
        & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE)
    ):
        raise OSError
    return fd, info


def _root(stack: ExitStack, root: Path) -> tuple[int, int, str]:
    root = Path(root).absolute()
    if ".." in root.parts or (os.name == "nt" and len(root.drive) != 2):
        raise ValueError(_UNAVAILABLE)
    fd = None
    for part in root.parts:
        fd, info = _step(stack, fd, part)
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError
    key = (
        os.path.normcase(str(root)),
        info.st_dev,
        info.st_ino,
        getattr(info, "st_birthtime_ns", None),
    )
    return fd, info.st_dev, hashlib.sha256(repr(key).encode()).hexdigest()


def workspace_identity(root: Path) -> str:
    """绑定目录位置和文件系统身份，目录中新增文件不改变授权。"""
    try:
        with ExitStack() as stack:
            return _root(stack, root)[2]
    except (OSError, ValueError):
        raise ValueError(_UNAVAILABLE) from None


class _RootChanged(Exception):
    pass


class _Sample(NamedTuple):
    chain: tuple[int, ...]
    kind: str
    size: int | None = None
    modified_ns: int | None = None
    changed_ns: int | None = None


def _sample(root: Path, identity: str, target: str) -> _Sample:
    with ExitStack() as stack:
        parent, device, actual = _root(stack, root)
        if identity != actual:
            raise _RootChanged
        parts = target.split("/")
        chain = []
        for i, part in enumerate(parts):
            try:
                parent, info = _step(stack, parent, part)
            except FileNotFoundError:
                return _Sample(tuple(chain), "missing")
            if info.st_dev != device:
                raise OSError
            chain.append(info.st_ino)
            if i < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                return _Sample(tuple(chain), "missing")
        if stat.S_ISDIR(info.st_mode):
            return _Sample(tuple(chain), "directory")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError
        return _Sample(
            tuple(chain), "file", info.st_size, info.st_mtime_ns, info.st_ctime_ns
        )


async def observe_file(
    root: Path,
    identity: str,
    path: str,
    *,
    guard: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """两次观察同一目标，检查期间目录、身份或文件版本有变化则不下结论。"""
    result = dict(
        status="unknown", reason=_UNAVAILABLE, size_bytes=None, modified_at=None
    )
    try:
        target = normalize_target(path)
    except ValueError:
        result["reason"] = "文件相对路径无效。"
        return result
    samples = []
    for index in range(2):
        if index:
            await asyncio.sleep(_SAMPLE_SECONDS)
        if guard is not None:
            await guard()
        try:
            samples.append(await asyncio.to_thread(_sample, root, identity, target))
        except _RootChanged:
            result["reason"] = "工作区已更换，请重新连接并授权。"
            return result
        except (OSError, ValueError, OverflowError):
            return result
    before, after = samples
    if before != after:
        result["reason"] = "路径或文件仍在变化，暂时无法核实。"
    elif after.kind == "missing":
        result.update(status="unsatisfied", reason="指定位置未找到文件。")
    elif after.kind == "directory":
        result.update(status="unsatisfied", reason="指定位置是文件夹。")
    elif after.modified_ns is not None:
        try:
            modified = datetime.fromtimestamp(after.modified_ns / 1e9, UTC)
        except (OSError, ValueError, OverflowError):
            return result
        result.update(
            status="satisfied" if after.size else "unsatisfied",
            reason="已找到指定的非空文件。" if after.size else "指定文件为空。",
            size_bytes=after.size,
            modified_at=modified.isoformat(),
        )
    return result
