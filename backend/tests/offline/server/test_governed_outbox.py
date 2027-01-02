"""A lagging authenticated socket cannot delay another user's RPC replies."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.server.rpc.connection import RpcConnection
from app.server.rpc.hub import RpcHub
from tests.offline.server.test_rpc_outbox import Socket


@pytest.mark.parametrize("cause", ["frames", "bytes", "authentication", "timeout"])
async def test_isolate_slow_server_subscriber_and_keep_other_fifo(cause, monkeypatch):
    hub = RpcHub()
    blocked, online = Socket(stalled=True), Socket()
    stuck = SimpleNamespace(active=AsyncMock(return_value=True))
    live = SimpleNamespace(active=AsyncMock(return_value=True))
    slow = RpcConnection(blocked, None, None, hub, session=stuck)
    fast = RpcConnection(online, None, None, hub, session=live)
    await hub.register(slow)
    await hub.register(fast)
    assert slow.MAX_FRAMES < RpcConnection.MAX_FRAMES
    assert slow.MAX_BYTES < RpcConnection.MAX_BYTES
    if cause == "timeout":
        slow.WRITE_TIMEOUT = 0.05
    if cause == "authentication":

        async def delayed_check():
            blocked.entered.set()
            await blocked.gate.wait()
            return False

        stuck.active.side_effect = delayed_check

    encoded = []
    serialize = RpcConnection.encode_notification

    def count(method, params):
        encoded.append(params["seq"])
        return serialize(method, params)

    monkeypatch.setattr(RpcConnection, "encode_notification", staticmethod(count))
    async with asyncio.timeout(3):
        await hub.broadcast("job.updated", {"seq": 1})
        await blocked.entered.wait()
        await fast.send_response(10, {"ok": True})
        assert encoded == [1]
        if cause == "frames":
            slow.MAX_FRAMES = 1
        if cause == "bytes":
            slow.MAX_BYTES = slow._pending_bytes
        await hub.broadcast("job.updated", {"seq": 2})
        if cause == "authentication":
            blocked.gate.set()
        await blocked.gone.wait()
        await hub.broadcast("job.updated", {"seq": 3})
        await fast.send_response(11, {"ok": True})
        assert not blocked.sent
        assert slow.is_closed and slow._pending_bytes == 0
        assert not fast.is_closed and hub.connection_count == 1
        assert [m.get("id") or m["params"]["seq"] for m in online.sent] == [
            1,
            10,
            2,
            3,
            11,
        ]
        assert live.active.await_count == 5
        await fast.disconnect(code=1000)
