"""协调同一记忆目录下的写入，避免等待者阻塞线程池。"""

from __future__ import annotations

import asyncio
import errno
import sys
from collections.abc import Callable
from typing import BinaryIO

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


def try_lock(handle: BinaryIO) -> bool:
    """只探测一次；等待者在事件循环上休眠。"""

    try:
        if sys.platform == "win32":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return False
        raise
    return True


def unlock(handle: BinaryIO) -> None:
    if sys.platform == "win32":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


async def run_file_write(action: Callable[..., None], *args: object) -> None:
    """取消协程无法停止正在写盘的线程。先等写入结束，再让上层释放目录锁。"""

    pending = asyncio.get_running_loop().run_in_executor(None, action, *args)
    cancelled = None
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError as exc:
            cancelled = exc
    pending.result()
    if cancelled is not None:
        raise cancelled
