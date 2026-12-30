"""Hot-switch the host's collaboration tools and workspace-scoped scheduler."""

from __future__ import annotations

import asyncio
import os
from enum import IntEnum
from pathlib import Path

from app.agents_tools import register_agent_tools, unregister_agent_tools
from app.models.registry import ModelAdapterRegistry
from app.tools.registry import ToolRegistry

from .store import Store


class Level(IntEnum):
    OFF = 0
    AUTOMATIC = 1
    FULL = 2


class Collaboration:
    def __init__(
        self,
        path: Path,
        registry: ModelAdapterRegistry,
        tools: ToolRegistry,
        *,
        provider,
        model,
        desktop: bool,
    ):
        self.store = Store(path)
        self.model = model
        self.provider = provider
        self.registry = registry
        self.tools = tools
        self.desktop = desktop
        self.current = None
        self.level = Level.OFF
        self.source = "default"
        self.lock = asyncio.Lock()
        self.closed = True

    async def start(self):
        flag = os.getenv("TASKMIND_SUBAGENTS")
        level = Level.AUTOMATIC if self.desktop else Level.OFF
        if flag in ("1", "0"):
            self.source = "environment"
            level = Level.FULL if flag == "1" else Level.OFF
        if self.desktop and self.store.path.is_file():
            await asyncio.to_thread(self.store.initialize)
            saved = await asyncio.to_thread(self.store.setting)
            if saved is not None:
                level = Level(saved)
                self.source = "desktop"
        if level:
            await self._enable(level)
        self.closed = False

    async def _enable(self, level, connected=None):
        from app.delegation import Supervisor

        worker = self.current or Supervisor(
            self.store.path, self.registry, provider=self.provider, model=self.model
        )
        saved = False
        try:
            if connected is not None:
                await asyncio.to_thread(self.store.configure, level, connected)
                saved = True
            if self.current is None:
                await worker.start()
            # Publish tool schemas only after the owner check and commit.
            if level == Level.FULL and self.level != Level.FULL:
                register_agent_tools(self.tools, worker)
        except BaseException:
            if self.current is None:
                await worker.close()
            if saved:
                await asyncio.to_thread(self.store.configure, self.level, lambda: True)
                self.source = "desktop"
            raise
        if level != Level.FULL and self.level == Level.FULL:
            unregister_agent_tools(self.tools)
        self.current = worker
        self.level = level

    async def configure(self, enabled, full, connected):
        await asyncio.to_thread(self.store.initialize)
        if enabled:
            await self._enable(Level.FULL if full else Level.AUTOMATIC, connected)
        else:
            worker = self.current
            if worker:
                # Fence submits waiting on SQLite even across a quick re-enable.
                worker.store.accepting = False
            try:
                jobs = await asyncio.to_thread(
                    self.store.configure, Level.OFF, connected
                )
            except BaseException:
                if worker:
                    worker.store.accepting = True
                raise
            if worker:
                await worker._halt(jobs)
                await self._stop()
        self.source = "desktop"

    async def _stop(self):
        if self.current:
            if self.level == Level.FULL:
                unregister_agent_tools(self.tools)
            await self.current.close()
            self.current = None
            self.level = Level.OFF

    async def close(self):
        async with self.lock:
            self.closed = True
            await self._stop()

    async def purge(self, owner):
        async with self.lock:
            if self.current:
                await self.current.purge(owner)
            elif self.store.path.is_file():
                await asyncio.to_thread(self.store.initialize)
                await asyncio.to_thread(self.store.purge, owner)

    async def snapshot(self, owner=None, parent=None):
        jobs = []
        if owner and self.store.path.is_file():
            jobs = await asyncio.to_thread(self.store.recent, owner, parent)
        return dict(
            enabled=self.current is not None,
            full=self.level == Level.FULL,
            source=self.source,
            jobs=jobs,
        )

    async def cancel(self, owner, job, connected):
        if self.current:
            await self.current.cancel_job(owner, job, connected)
        elif self.store.path.is_file():
            await asyncio.to_thread(self.store.cancel_job, owner, job, connected)
        else:
            raise PermissionError("Unknown child job")
