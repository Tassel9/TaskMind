"""同机同库的宿主执行权。独立锁文件不占用业务库的读写事务。"""

from __future__ import annotations

import sqlite3
from pathlib import Path


class DatabaseInUseError(RuntimeError):
    """已有宿主或直接运行的任务持有该数据库的执行权。"""


class DatabaseOwner:
    """用 SQLite 本地文件锁实现跨平台互斥，进程退出后由系统释放。

    Application 在初始化之前独占至关闭。脱离宿主使用 RunManager 时，
    执行任务持共享锁，恢复必须独占。锁文件始终保留，避免删除再创建时
    两个进程锁住不同的文件。文件中不保存业务数据或易过期的 PID。
    """

    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path).expanduser().resolve()
        self._lock_path = self.database_path.with_name(
            self.database_path.name + ".owner.lock"
        )
        self._connection: sqlite3.Connection | None = None
        self._exclusive = False

    def acquire(self, *, shared: bool = False) -> None:
        if self._connection is not None:
            raise RuntimeError("database lock already acquired")
        if self.database_path.exists() and self.database_path.stat().st_nlink > 1:
            raise DatabaseInUseError(
                f"TaskMind 数据库存在多个硬链接，无法独占：{self.database_path}"
            )
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self._lock_path, timeout=0, isolation_level=None, check_same_thread=False
        )
        try:
            if shared:
                connection.execute("BEGIN")
                # BEGIN 本身是延迟事务，第一次读取才真正取得共享锁。
                connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            else:
                connection.execute("BEGIN EXCLUSIVE")
        except BaseException as exc:
            connection.close()
            if isinstance(exc, sqlite3.OperationalError) and getattr(
                exc, "sqlite_errorcode", None
            ) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise DatabaseInUseError(
                    f"TaskMind 数据库已有执行者：{self.database_path}"
                ) from exc
            raise
        self._connection = connection
        self._exclusive = not shared

    def require_exclusive(self, database_path: str | Path) -> None:
        if not self._exclusive or self.database_path != Path(database_path).resolve():
            raise RuntimeError("missing database ownership")

    def release(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None
            self._exclusive = False


def acquire_guard(
    database_path: str | Path,
    owner: DatabaseOwner | None,
    *,
    shared: bool,
) -> DatabaseOwner | None:
    """复用宿主持有的执行权，独立调用时返回需由调用方释放的锁。"""

    if owner is not None:
        owner.require_exclusive(database_path)
        return None
    guard = DatabaseOwner(database_path)
    guard.acquire(shared=shared)
    return guard
