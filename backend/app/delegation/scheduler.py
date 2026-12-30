"""Only explicit background jobs outlive a parent. Never copy its contextvars."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import sqlite3
import time

from .store import uid

logger = logging.getLogger(__name__)


class Scheduler:
    lease_seconds = 15
    concurrency = 4

    async def start(self):
        if not self.closed:
            return
        await asyncio.to_thread(self.store.initialize)
        self.closed = False
        self._active = {}
        self._foreground = {}
        self._wake = asyncio.Event()
        self._loop_task = asyncio.create_task(
            self._poll(), context=contextvars.Context()
        )

    async def close(self):
        if self.closed:
            return
        self.closed = True
        self._wake.set()
        await self._loop_task
        running = list(self._active.values())
        for worker in running:
            worker.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    async def spawn(
        self, owner, run_id, task, *, session_id=None, request_id=None, deliver_to=None
    ):
        if self.closed:
            raise RuntimeError("Supervisor closed")
        entry = await asyncio.to_thread(
            self.store.submit,
            owner,
            run_id,
            request_id or uid(),
            task,
            session_id,
            background=True,
            deliver_to=deliver_to,
        )
        self._wake.set()
        return entry

    async def wait(self, owner, job_id, *, timeout=8):
        if not 0 <= timeout <= 20:
            raise ValueError("Wait must be between 0 and 20 seconds")
        end = time.monotonic() + timeout
        while True:
            entry = await asyncio.to_thread(self.store.fetch, owner, job_id)
            remaining = end - time.monotonic()
            if remaining <= 0 or entry["status"] not in {"queued", "running"}:
                return entry
            await asyncio.sleep(min(0.05, remaining))

    async def _halt(self, jobs):
        workers = [
            group[j]
            for j in jobs
            for group in (self._active, self._foreground)
            if j in group
        ]
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

    async def cancel_job(self, owner, job, connected):
        await self._halt(
            await asyncio.to_thread(self.store.cancel_job, owner, job, connected)
        )
        self._wake.set()

    async def cancel(self, owner, session_id):
        jobs = await asyncio.to_thread(self.store.stop, owner, session_id)
        await self._halt(jobs)
        return dict(session_id=session_id, status="stopped", cancelled=len(jobs))

    async def cancel_parent(self, run_id):
        await self._halt(await asyncio.to_thread(self.store.stop_parent, run_id))

    async def purge(self, owner):
        await self._halt(await asyncio.to_thread(self.store.purge, owner))

    async def _poll(self):
        while not self.closed:
            self._wake.clear()
            try:
                capacity = self.concurrency - len(self._active)
                if capacity > 0:
                    rows = await asyncio.to_thread(self.store.candidates, capacity)
                    for owner, job in rows:
                        if self.closed or job in self._active:
                            continue
                        task = asyncio.create_task(self._worker(owner, job))
                        self._active[job] = task
                        task.add_done_callback(
                            lambda done, j=job: self._remove(j, done)
                        )
            except (OSError, sqlite3.Error):
                logger.exception("Child job scan failed")
            if not self.closed:
                try:
                    await asyncio.wait_for(self._wake.wait(), 1)
                except TimeoutError:
                    pass

    def _remove(self, job, task):
        self._active.pop(job, None)
        if not task.cancelled() and (err := task.exception()):
            logger.warning("Child worker stopped (%s)", type(err).__name__)
        self._wake.set()

    async def _worker(self, owner, job):
        entry, work = await asyncio.to_thread(
            self.store.claim, owner, job, lease_seconds=self.lease_seconds
        )
        if work is None:
            return
        run = entry["run_id"]
        work_task = asyncio.create_task(self._perform(entry, work))
        try:
            while True:
                done, _ = await asyncio.wait(
                    {work_task}, timeout=self.lease_seconds / 3
                )
                if done:
                    await work_task
                    return
                if not await asyncio.to_thread(
                    self.store.renew, job, run, self.lease_seconds
                ):
                    return
        finally:
            if not work_task.done():
                work_task.cancel()
            await asyncio.gather(work_task, return_exceptions=True)
            await asyncio.to_thread(self.store.release, job, run)
