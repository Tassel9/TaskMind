"""Synthetic pairings and real per-workspace storage. No external devices."""

import asyncio
import hashlib
import secrets
from time import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.server.governed import device, devices
from app.server.governed.app import create_server
from app.server.governed.identity import IdentityStore
from app.server.rpc import JsonRpcError, RpcContext, RpcDispatcher

_TEXT = "租户甲的模拟周报"
_VERSION = "a" * 64


def _pair(key, expires_at, text=_TEXT):
    return {
        "device_name": "笔记本",
        "label": "周报",
        "version": _VERSION,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "expires_at": expires_at,
        "key_digest": hashlib.sha256(key.encode()).hexdigest(),
    }


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    clock = [1000]
    monkeypatch.setattr(devices, "time", lambda: clock[0])
    dispatcher = RpcDispatcher()
    devices.register(dispatcher)
    space = SimpleNamespace(root=tmp_path)

    async def rpc(method, params, owner="alice", workspace=space):
        principal = SimpleNamespace(user_id=owner)
        session = SimpleNamespace(principal=principal)
        ctx = RpcContext(workspace, SimpleNamespace(session=session), request_id=1)
        return await dispatcher.dispatch("device." + method, params, ctx)

    key = secrets.token_urlsafe(32)
    grant = (await rpc("pair", _pair(key, 1600)))["grant"]
    return space, rpc, {"grant_id": grant["grant_id"], "key": key}, clock


async def test_account_and_device_authorization(setup, tmp_path):
    space, rpc, auth, _ = setup
    listing = await rpc("list", {})
    assert auth["key"] not in str(listing) and "key_digest" not in str(listing)
    assert "sha256" not in str(listing) and _TEXT not in str(listing)
    assert not (await rpc("list", {}, owner="bob"))["grants"]
    for owner, key in (("bob", auth["key"]), ("alice", secrets.token_urlsafe(32))):
        with pytest.raises(JsonRpcError) as error:
            await rpc("poll", dict(auth, key=key), owner=owner)
        assert key not in str(error.value)
    with pytest.raises(JsonRpcError):
        await rpc("pair", dict(_pair(auth["key"], 1600), path="/not/accepted"))
    with pytest.raises(JsonRpcError):
        await rpc("pair", _pair(auth["key"], 1601))  # cannot extend a pairing
    with pytest.raises(JsonRpcError):
        await rpc("pair", _pair(secrets.token_urlsafe(32), 1001 + devices.MAX_TTL))
    other = SimpleNamespace(root=tmp_path / "other")
    other.root.mkdir()
    with pytest.raises(ValueError):
        await devices.request_input(other, auth["grant_id"], "job", 1400)
    assert (await rpc("poll", auth))["request"] is None


async def test_offline_until_scheduled_then_retry_after_restart(setup):
    space, rpc, auth, _ = setup
    grant_id = auth["grant_id"]
    await devices.reserve_input(space, grant_id, "job", 1500)
    await devices.reserve_input(space, grant_id, "job", 1700)
    assert (await rpc("poll", auth))["request"] is None
    with pytest.raises(ValueError):
        await devices.reserve_input(space, grant_id, "other", 1500)
    assert await devices.request_input(space, grant_id, "job", 1700) is None
    request = (await rpc("poll", auth))["request"]
    assert request["deadline"] == 1500
    assert set(request) == {"request_id", "job_id", "version", "deadline"}
    reopened = SimpleNamespace(root=space.root)
    assert await devices.request_input(reopened, grant_id, "job", 1500) is None
    assert (await rpc("poll", auth))["request"] == request
    claim = dict(auth, request_id=request["request_id"], claim_id=uuid4().hex)
    reply = dict(claim, version=_VERSION, text=_TEXT)
    with pytest.raises(JsonRpcError):
        await rpc("reply", reply)
    await rpc("claim", claim)
    await rpc("claim", claim)
    with pytest.raises(JsonRpcError):
        await rpc("claim", dict(claim, claim_id=uuid4().hex))
    for override in ({"text": "changed"}, {"version": "e" * 64}, {"deny": "declined"}):
        with pytest.raises(JsonRpcError):
            await rpc("reply", {**reply, **override})
    result = await rpc("reply", reply)
    assert result == await rpc("reply", reply)
    assert result["grant"]["receipt"]["request_id"] == request["request_id"]
    assert result["grant"]["state"] == "delivered"
    assert (await rpc("poll", auth))["request"] is None
    assert _TEXT not in str(result) and _TEXT not in str(await rpc("list", {}))
    for _ in range(2):
        assert await devices.request_input(reopened, grant_id, "job", 1500) == _TEXT
    with pytest.raises(ValueError):
        await devices.request_input(reopened, grant_id, "different", 1500)


async def test_only_one_concurrent_job_reserves_grant(setup):
    space, _, auth, _ = setup
    results = await asyncio.gather(
        *(
            devices.reserve_input(space, auth["grant_id"], key, 1400)
            for key in ("first", "second")
        ),
        return_exceptions=True,
    )
    assert results.count(None) == 1
    assert sum(isinstance(x, ValueError) for x in results) == 1


@pytest.mark.parametrize("reason", ["revoke", "cancel", "timeout", "deny"])
async def test_closed_request_rejects_late_replies(setup, reason):
    space, rpc, auth, clock = setup
    grant_id = auth["grant_id"]
    await devices.request_input(space, grant_id, "job", 1300)
    item = (await rpc("poll", auth))["request"]
    claim = dict(auth, request_id=item["request_id"], claim_id=uuid4().hex)
    await rpc("claim", claim)
    if reason == "cancel":
        await devices.cancel_input(space, grant_id, "job")
    elif reason == "revoke":
        await rpc("revoke", {"grant_id": grant_id})
    elif reason == "timeout":
        clock[0] = 1300
    else:
        await rpc("reply", dict(claim, deny="declined", version=_VERSION))
    assert (await rpc("poll", auth))["request"] is None
    with pytest.raises(JsonRpcError):
        await rpc("claim", claim)
    with pytest.raises(JsonRpcError):
        await rpc("reply", dict(claim, text=_TEXT, version=_VERSION))
    with pytest.raises(ValueError):
        await devices.request_input(space, grant_id, "job", 1500)


@pytest.mark.parametrize("raw", [b"", b"\0", b"\xff", b"a" * 8193])
def test_not_a_small_utf8_file(tmp_path, raw):
    path = tmp_path / "input.txt"
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        device._snapshot(path)


def test_device_to_server_one_read_with_lost_responses(tmp_path, monkeypatch, capsys):
    owner = IdentityStore(tmp_path / "accounts.sqlite3")
    name = "member"
    password = "unit-test passphrase"
    principal = owner.bootstrap(name, password)
    token, _ = owner.login(name, password)
    path = tmp_path / "private-file.txt"
    path.write_text(_TEXT, encoding="utf8")
    args = SimpleNamespace(
        file=path,
        username=name,
        name="demo",
        label="weekly",
        url="http://127.0.0.1",
        ttl=180,
        ask=False,
    )
    monkeypatch.setattr("builtins.input", lambda _: "YES")
    monkeypatch.setattr(device, "sleep", lambda _: None)
    calls = []
    reads = []
    snapshot = device._snapshot

    def read(target):
        reads.append(target)
        return snapshot(target)

    monkeypatch.setattr(device, "_snapshot", read)
    with TestClient(create_server(tmp_path)) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        space = client.portal.call(client.app.state.workspaces.get, principal)
        deadline = int(time()) + args.ttl

        def send(method, params):
            assert len(calls) < 12
            assert str(path) not in str(params) and path.name not in str(params)
            result = device._rpc(client, method, params)
            if method == "pair":
                grant = result["grant"]["grant_id"]
                client.portal.call(devices.request_input, space, grant, "job", deadline)
            calls.append(method)
            if calls.count(method) == 1:
                raise httpx.ReadError("temporary disconnect")
            return result

        assert device._serve(args, send) == 0
        grant = device._rpc(client, "list", {})["grants"][0]
        text = client.portal.call(
            devices.request_input, space, grant["grant_id"], "job", deadline
        )
        assert text == _TEXT
        assert reads == [path, path]  # local authorization, then one requested read
        assert calls == ["pair"] * 2 + ["poll"] * 2 + ["claim"] * 2 + ["reply"] * 2
        assert _TEXT not in capsys.readouterr().out


@pytest.mark.parametrize(
    "scenario", ["changed", "declined", "expired", "revoked", "external-path"]
)
def test_device_never_sends_new_version_or_denied_content(
    tmp_path, monkeypatch, scenario
):
    path = tmp_path / "private.txt"
    path.write_text(_TEXT, encoding="utf8")
    args = SimpleNamespace(
        file=path,
        username="demo",
        name="demo",
        label="weekly",
        url="http://127.0.0.1",
        ttl=60,
        ask=True,
    )
    answers = iter(["YES", "NO" if scenario == "declined" else "YES"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    received = []
    reads = []
    snapshot = device._snapshot

    def read(target):
        reads.append(target)
        return snapshot(target)

    monkeypatch.setattr(device, "_snapshot", read)
    metadata = {}
    deadline = int(time()) + 30

    def send(method, params):
        if method == "pair":
            metadata.update(params)
            return {"grant": {"grant_id": uuid4().hex}}
        if method == "poll":
            if scenario == "changed":
                path.write_text("修改后的版本", encoding="utf8")
            return {
                "state": "waiting",
                "request": {
                    "version": metadata["version"],
                    **({"path": "other.txt"} if scenario == "external-path" else {}),
                    "deadline": deadline,
                    "request_id": uuid4().hex,
                    "job_id": "job",
                },
            }
        if method == "claim":
            if scenario == "revoked":
                raise ValueError("revoked")
            return {"deadline": 0 if scenario == "expired" else deadline}
        assert method == "reply"
        received.append(params)
        return {"grant": {"state": "denied"}}

    if scenario in {"changed", "declined"}:
        assert device._serve(args, send) == 1
        assert len(received) == 1 and "text" not in received[0]
    else:
        with pytest.raises((TimeoutError, ValueError)):
            device._serve(args, send)
        assert not received
    assert len(reads) == (2 if scenario == "changed" else 1)
