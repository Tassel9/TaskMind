"""Desktop Host tool-result policy, isolated by database and by run."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock

from .config import ContextSettings
from .elastic import BudgetMode


class BudgetConflict(Exception):
    """A different window saved a change, or an explicit Host setting is active."""


class DesktopContextBudget:
    def __init__(self, database: Path, settings: ContextSettings) -> None:
        self._database = database
        self._pinned = ContextVar[BudgetMode | None]("desktop_budget", default=None)
        self._lock = Lock()
        self._trace = settings.context_budget_trace
        self._explicit = "context_budget_mode" in settings.model_fields_set
        self._state = (settings.context_budget_mode, 0)
        if not self._explicit:
            with closing(sqlite3.connect(database)) as db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS desktop_context_budget ("
                    "id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL,"
                    "revision INTEGER NOT NULL CHECK(revision>0))"
                )
                self._state = self._read(db)

    @staticmethod
    def _read(db: sqlite3.Connection) -> tuple[BudgetMode, int]:
        row = db.execute(
            "SELECT mode,revision FROM desktop_context_budget WHERE id=1"
        ).fetchone()
        return (BudgetMode(row[0]), row[1]) if row else (BudgetMode.WATERMARK, 0)

    @property
    def mode(self) -> BudgetMode:
        return self._pinned.get() or self._state[0]

    @contextmanager
    def pin(self) -> Iterator[None]:
        token = self._pinned.set(self._state[0])
        try:
            yield
        finally:
            self._pinned.reset(token)

    def snapshot(self) -> dict[str, object]:
        mode, revision = self._state
        return {
            "mode": mode.value,
            "revision": revision,
            "source": "environment"
            if self._explicit
            else ("desktop" if revision else "default"),
            "trace": self._trace,
        }

    async def update(
        self,
        mode: BudgetMode,
        expected_revision: int,
        still_connected: Callable[[], bool],
    ) -> dict[str, object]:
        if self._explicit:
            raise BudgetConflict
        return await asyncio.to_thread(
            self._save, mode, expected_revision, still_connected
        )

    def _save(
        self,
        mode: BudgetMode,
        expected: int,
        still_connected: Callable[[], bool],
    ) -> dict[str, object]:
        # Serialize commit and publication even if an RPC awaiting the worker
        # is cancelled. A run reads a single immutable snapshot without I/O.
        with self._lock, closing(sqlite3.connect(self._database)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                self._state = self._read(db)
                if self._state[1] != expected:
                    raise BudgetConflict
                db.execute(
                    "INSERT INTO desktop_context_budget(id,mode,revision) VALUES(1,?,?)"
                    " ON CONFLICT(id) DO UPDATE SET "
                    "mode=excluded.mode,revision=excluded.revision",
                    (mode.value, expected + 1),
                )
                if not still_connected():
                    raise BudgetConflict
            self._state = (mode, expected + 1)
            return self.snapshot()


@contextmanager
def pin_budget(manager: object) -> Iterator[None]:
    """Pin a policy for one AgentRuntime execution, including concurrent runs."""
    store = getattr(manager, "desktop_budget", None)
    if isinstance(store, DesktopContextBudget):
        with store.pin():
            yield
    else:
        yield
