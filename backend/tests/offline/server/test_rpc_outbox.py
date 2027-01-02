"""Saturate one real connection without parking the broadcaster."""

import asyncio
import json

import pytest
from fastapi import WebSocketDisconnect

from app.server.rpc.connection import RpcConnection
from app.server.rpc.hub import RpcHub


class Socket:
    def __init__(self, *, stalled=False):
        self.gate = asyncio.Event()
        if not stalled:
            self.gate.set()
        self.entered = asyncio.Event()
        self.gone = asyncio.Event()
        self.sent = []
        self.code = None

    async def receive_text(self):
        await self.gone.wait()
        raise WebSocketDisconnect()

    async def send_text(self, text):
        self.entered.set()
        await self.gate.wait()
        self.sent.append(json.loads(text))

    async def close(self, *, code):
        self.code = code
        self.gone.set()


async def connect(hub, *, stalled=False):
    sock = Socket(stalled=stalled)
    conn = RpcConnection(sock, None, None, hub)
    await hub.register(conn)
    return conn, sock


@pytest.mark.parametrize("cause", ["bytes", "frames", "timeout", "failure"])
async def test_stalled_subscriber_disconnected_and_replaced(cause):
    hub = RpcHub()
    slow, peer = await connect(hub, stalled=True)
    fast, client = await connect(hub)
    slow.MAX_FRAMES = 2
    if cause == "timeout":
        slow.WRITE_TIMEOUT = 0.03
    elif cause == "failure":
        async def fail(text):
            raise OSError("synthetic failure")

        peer.send_text = fail
    receiver = asyncio.create_task(slow.run())
    async with asyncio.timeout(3):
        await hub.broadcast("agent.event", {"delta": "汉" * 128})
        if cause != "failure":
            await peer.entered.wait()
            if cause == "bytes":
                # Count UTF-8 bytes including the in-flight frame.
                assert slow._pending_bytes == len(
                    json.dumps(client.sent[0], ensure_ascii=False).encode()
                )
                slow.MAX_BYTES = slow._pending_bytes + 100
            waiter = asyncio.create_task(slow.send_response(1, "ok"))
            await asyncio.sleep(0)
            if cause in ("frames", "bytes"):
                await hub.broadcast("run.status", {"status": "cancelled"})
            await waiter
        await receiver
        assert slow.is_closed and peer.code == 1013
        assert not slow._outbox and slow._pending_bytes == 0
        assert hub.connection_count == 1 and not fast.is_closed
        await fast.send_response(2, "cancelled")
        assert client.sent[-1]["result"] == "cancelled"
        replacement, fresh = await connect(hub)
        await hub.broadcast("approval.requested", {"id": "next"})
        await replacement.send_response(3, "ok")
        assert fresh.sent[0]["method"] == "approval.requested"
        assert fresh.sent[1]["id"] == 3


async def test_backlog_preserves_order_and_cancelled_waiter_does_not_kill_writer():
    hub = RpcHub()
    conn, sock = await connect(hub, stalled=True)
    async with asyncio.timeout(2):
        await hub.broadcast("agent.event", {"delta": "text"})
        await sock.entered.wait()
        reply = asyncio.create_task(conn.send_response(4, "approved"))
        await asyncio.sleep(0)
        reply.cancel()
        await asyncio.gather(reply, return_exceptions=True)
        await hub.broadcast("agent.event", {"type": "agent_completed"})
        await hub.broadcast("run.status", {"status": "completed"})
        sock.gate.set()
        await conn.send_response(5, "done")
        assert [m.get("method", m.get("id")) for m in sock.sent] == [
            "agent.event", 4, "agent.event", "run.status", 5,
        ]
        assert not conn.is_closed
        for i in range(2 * conn.MAX_FRAMES):
            await hub.broadcast("agent.event", {"delta": str(i)})
        await conn.send_response(6, "done")
        assert len(sock.sent) == 2 * conn.MAX_FRAMES + 6


async def test_peer_disconnect_releases_waiters_and_keeps_requests_alive():
    hub = RpcHub()
    conn, sock = await connect(hub, stalled=True)
    receiver = asyncio.create_task(conn.run())
    work = asyncio.Event()
    active = asyncio.create_task(work.wait())
    conn._tasks.add(active)
    async with asyncio.timeout(2):
        reply = asyncio.create_task(conn.send_response(1, "ok"))
        await sock.entered.wait()
        sock.gone.set()
        await asyncio.gather(receiver, reply)
        assert conn.is_closed and not conn._outbox and not active.done()
        work.set()
        await active


async def test_workspace_switch_discards_queued_events_but_keeps_pending_replies():
    old, new = RpcHub(), RpcHub()
    main, sock = await connect(old, stalled=True)
    async with asyncio.timeout(2):
        # Hold a real write in progress, with both a notification and an RPC
        # reply queued behind it. Only the reply still has an awaiting caller.
        await old.broadcast("agent.event", {"delta": "started"})
        await sock.entered.wait()
        await old.broadcast("approval.required", {"id": "old"})
        reply = asyncio.create_task(main.send_response(1, "old request"))
        await asyncio.sleep(0)
        main.switch_workspace(None, new)
        await new.register(main)
        await old.broadcast("agent.event", {"delta": "late"})
        await old.retire(main)
        sock.gate.set()
        await main.send_response(2, "switched")
        await reply
        await new.broadcast("approval.required", {"id": "new"})
        await main.send_response(3, "done")

    assert [m.get("params", m.get("result")) for m in sock.sent] == [
        {"delta": "started"}, "old request", "switched", {"id": "new"}, "done",
    ]
    assert not main.is_closed and not main._outbox and main._pending_bytes == 0


async def test_retiring_approval_window_cancels_writes_and_requests_reconnect():
    old = RpcHub()
    main, _ = await connect(old)
    peer, sock = await connect(old, stalled=True)
    async with asyncio.timeout(2):
        receiver = asyncio.create_task(peer.run())
        await old.broadcast("approval.required", {"id": "old"})
        await sock.entered.wait()
        waiter = asyncio.create_task(peer.send_response(1, "old reply"))
        await asyncio.sleep(0)
        await old.retire(main)
        # A failed reconnect is gathered by the hub. Check the actual wire.
        assert sock.code == 1012 and peer.is_closed
        await asyncio.gather(receiver, waiter)
        assert not peer._outbox and peer._pending_bytes == 0
        assert not sock.sent and not main.is_closed
        assert old.connection_count == 0


async def test_switch_before_writer_starts_drops_all_previous_notifications():
    hub = RpcHub()
    main, sock = await connect(hub)
    await main.send_notification("approval.required", {"id": "old"})
    main.switch_workspace(None, RpcHub())
    await main.send_response(1, "switched")
    assert [m["result"] for m in sock.sent] == ["switched"]
    assert main._pending_bytes == 0
