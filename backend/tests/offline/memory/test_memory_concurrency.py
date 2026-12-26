"""同目录下不同 Manager 及独立进程共享写入边界。"""

from __future__ import annotations

import asyncio
import multiprocessing
import threading
from multiprocessing.connection import Connection
from pathlib import Path
from typing import BinaryIO

import pytest

from app.memory import MemoryManager, MemoryRecord
from app.memory import manager as manager_module


def _manager(root: Path, capacity: int = 1) -> MemoryManager:
    return MemoryManager(root, max_active=capacity, hybrid_search_enabled=False)


@pytest.mark.asyncio
async def test_many_managers_share_capacity_ids_and_index(tmp_path: Path) -> None:
    managers = [_manager(tmp_path, 3) for _ in range(8)]
    async with asyncio.timeout(10):
        await asyncio.gather(*(m.initialize() for m in managers))
        results = await asyncio.gather(
            *(
                m.create_if_capacity(title=str(i), summary="cue", content="body")
                for i, m in enumerate(managers)
            )
        )
    saved = [r for r in results if r is not None]
    assert len(saved) == len({r.id for r in saved}) == 3
    records = await managers[0].list()
    assert sorted(r.render_markdown() for r in saved) == sorted(
        r.render_markdown() for r in records
    )
    assert await managers[0].index.load() == managers[0].index.render(records)


@pytest.mark.asyncio
async def test_same_revision_has_one_winner_across_managers(tmp_path: Path) -> None:
    first = _manager(tmp_path)
    await first.initialize()
    record = await first.create(title="old", summary="old", content="old")
    async with asyncio.timeout(10):
        results = await asyncio.gather(
            *(
                _manager(tmp_path).update_if_revision(
                    record.id,
                    expected_revision=record.revision,
                    title=value,
                    summary=value,
                    content=value,
                    reason="user correction",
                )
                for value in ("A", "B")
            ),
            return_exceptions=True,
        )
    (winner,) = [r for r in results if isinstance(r, MemoryRecord)]
    (error,) = [r for r in results if isinstance(r, ValueError)]
    assert "revision conflict" in str(error)
    assert winner.revision == record.revision + 1
    (stored,) = await first.list()
    assert stored.render_markdown() == winner.render_markdown()
    assert await first.index.load() == first.index.render((winner,))


def _create_in_child(root: Path, pipe: Connection) -> None:
    """在容量检查与写入之间暂停，父进程必须等待并重新检查容量。"""

    manager = _manager(root)
    count = manager.store.count_active

    async def pause_after_count() -> int:
        active = await count()
        pipe.send(active)
        assert pipe.poll(15)
        pipe.recv()
        return active

    manager.store.count_active = pause_after_count
    with pipe:
        result = asyncio.run(
            manager.create_if_capacity(title="child", summary="cue", content="body")
        )
        assert result is not None


@pytest.mark.asyncio
async def test_process_capacity_and_cancelled_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    await manager.initialize()
    observed = asyncio.Event()
    try_lock = manager_module.try_lock

    def watch_lock(handle: BinaryIO) -> bool:
        locked = try_lock(handle)
        if not locked:
            observed.set()
        return locked

    monkeypatch.setattr(manager_module, "try_lock", watch_lock)
    spawn = multiprocessing.get_context("spawn")
    parent, child = spawn.Pipe()
    process = spawn.Process(target=_create_in_child, args=(tmp_path, child))
    process.start()
    child.close()
    try:
        assert await asyncio.to_thread(parent.poll, 15)
        assert parent.recv() == 0
        async with asyncio.timeout(5):
            waiter = asyncio.create_task(manager.initialize())
            await observed.wait()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            observed.clear()
            contender = asyncio.create_task(
                manager.create_if_capacity(
                    title="parent", summary="cue", content="body"
                )
            )
            await observed.wait()
            parent.send("continue")
            assert await contender is None
        await asyncio.to_thread(process.join, 10)
        assert process.exitcode == 0
        (winner,) = await manager.list()
        assert winner.title == "child"
    finally:
        parent.close()
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 5)
        process.close()


@pytest.mark.asyncio
async def test_cancel_during_write_holds_lock_until_thread_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    await manager.initialize()
    started = threading.Event()
    proceed = threading.Event()
    original = manager.index._write_atomic

    def delayed_write(content: str) -> None:
        started.set()
        assert proceed.wait(10)
        original(content)

    monkeypatch.setattr(manager.index, "_write_atomic", delayed_write)
    writer = asyncio.create_task(
        manager.create(title="first", summary="cue", content="body")
    )
    try:
        assert await asyncio.to_thread(started.wait, 5)
        for _ in range(2):
            writer.cancel()
            await asyncio.sleep(0)
        assert not writer.done()
        with (tmp_path / ".memory.lock").open("a+b") as handle:
            assert not manager_module.try_lock(handle)
    finally:
        proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await writer
    second = _manager(tmp_path)
    async with asyncio.timeout(5):
        await second.initialize()
    assert await second.index.load() == second.index.render(await second.list())
