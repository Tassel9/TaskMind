"""Bound concurrent Shell and stdio jobs across all event loops in one Host."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from threading import Lock

from app.run_scope import ensure_active

from .errors import SandboxUnavailableError
from .windows import BACKEND


class SandboxCapacity:
    def __init__(self, limit: int, pending: int = 64):
        if limit < 1 or pending < 1:
            raise ValueError("invalid sandbox capacity")
        self._free = limit
        self._pending = pending
        self._queue = deque()
        self._lock = Lock()

    @asynccontextmanager
    async def slot(self, backend: str):
        if backend != BACKEND:
            yield
            return
        ticket = object()
        with self._lock:
            if len(self._queue) >= self._pending:
                raise SandboxUnavailableError("sandbox queue full")
            self._queue.append(ticket)
        acquired = False
        try:
            while not acquired:
                ensure_active()
                with self._lock:
                    if self._free and self._queue[0] is ticket:
                        self._queue.popleft()
                        self._free -= 1
                        acquired = True
                if not acquired:
                    await asyncio.sleep(0.02)
            yield
        finally:
            with self._lock:
                if acquired:
                    self._free += 1
                else:
                    self._queue.remove(ticket)


capacity = SandboxCapacity(4)
