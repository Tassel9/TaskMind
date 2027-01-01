import asyncio

import pytest

from app.sandbox.capacity import BACKEND, SandboxCapacity
from app.sandbox.errors import SandboxUnavailableError


async def test_fifo_cancel_and_overflow():
    pool = SandboxCapacity(1, pending=2)
    events = []

    async def worker(n):
        async with pool.slot(BACKEND):
            events.append(n)

    async with pool.slot(BACKEND):
        one = asyncio.create_task(worker(1))
        two = asyncio.create_task(worker(2))
        await asyncio.sleep(0)
        with pytest.raises(SandboxUnavailableError):
            await worker(3)
        one.cancel()
        with pytest.raises(asyncio.CancelledError):
            await one
        three = asyncio.create_task(worker(3))
        await asyncio.sleep(0)
        async with pool.slot("host"):
            assert not events
    await asyncio.wait_for(asyncio.gather(two, three), 2)
    assert events == [2, 3]


async def test_slot_returned_when_running_task_is_cancelled():
    pool = SandboxCapacity(1)
    started = asyncio.Event()

    async def worker():
        async with pool.slot(BACKEND):
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(worker())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with asyncio.timeout(1), pool.slot(BACKEND):
        pass
