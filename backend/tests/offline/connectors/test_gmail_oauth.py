"""Exercise a real loopback callback with a fake browser. No Google account required."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from app.connectors.gmail import GmailError, GmailProvider, GoogleSettings
from app.connectors.gmail_oauth import SCOPES, Credential, WindowsVault, consent
from app.paths import CREDENTIAL_NAMESPACE


async def _listen(timeout=3):
    urls = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def open_mock(url):
        loop.call_soon_threadsafe(urls.put_nowait, url)
        return True

    task = asyncio.create_task(
        consent("fake-app", open_browser=open_mock, timeout=timeout)
    )
    url = urlsplit(await asyncio.wait_for(urls.get(), 2))
    assert url.hostname == "accounts.google.com"
    query = parse_qs(url.query)
    assert set(query["scope"][0].split()) == set(SCOPES)
    assert query["code_challenge_method"] == ["S256"]
    assert "client_secret" not in query and "code_verifier" not in query
    callback = urlsplit(query["redirect_uri"][0])
    assert callback.hostname == "127.0.0.1" and callback.port
    return task, callback, query


async def _callback(callback, query, host=None):
    reader, writer = await asyncio.open_connection(callback.hostname, callback.port)
    request = (
        f"GET {callback.path}?{query} HTTP/1.1\r\n"
        f"Host: {host or callback.netloc}\r\n\r\n"
    )
    writer.write(request.encode())
    try:
        return await asyncio.wait_for(reader.read(), 2)
    finally:
        writer.close()
        await writer.wait_closed()


async def test_real_loopback_state_pkce_and_single_use():
    task, callback, auth = await _listen()
    state = auth["state"][0]
    valid = f"state={state}&code=test-code"
    assert not await _callback(callback, "state=wrong&code=another")
    assert not await _callback(callback, valid + "&state=duplicate")
    assert not await _callback(callback, valid, "wrong.example.org")
    assert not task.done()
    page = await _callback(callback, valid)
    assert b"test-code" not in page and b"no-store" in page
    exchange = await task
    assert exchange["code"] == "test-code"
    assert exchange["redirect_uri"] == callback.geturl()
    digest = hashlib.sha256(exchange["code_verifier"].encode()).digest()
    assert (
        base64.urlsafe_b64encode(digest).decode().rstrip("=")
        == auth["code_challenge"][0]
    )
    with pytest.raises(OSError):
        await _callback(callback, valid)


async def test_oauth_denied_canceled_and_timeout():
    task, callback, auth = await _listen()
    await _callback(callback, f"state={auth['state'][0]}&error=access_denied")
    with pytest.raises(GmailError, match="取消"):
        await task
    task, callback, _ = await _listen()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(OSError):
        await _callback(callback, "code=nope")
    with pytest.raises(GmailError, match="超时"):
        await consent("app", open_browser=lambda _: True, timeout=0.04)


def test_mock_windows_credentials_are_isolated_and_deletable(monkeypatch):
    data = {}

    class Missing(Exception):
        winerror = 1168

    def delete(key, kind):
        if not data.pop(key, None):
            raise Missing()

    def write(record):
        text = record["CredentialBlob"]
        assert isinstance(text, str)
        data[record["TargetName"]] = {"CredentialBlob": text.encode("utf-16-le")}

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(
        sys.modules,
        "win32cred",
        SimpleNamespace(
            CRED_TYPE_GENERIC=1,
            CRED_PERSIST_LOCAL_MACHINE=2,
            CredRead=lambda key, kind: data[key],
            CredWrite=write,
            CredDelete=delete,
        ),
    )
    vault = WindowsVault()
    cred = Credential("client", "subject", "a@example.org", "mock-refresh")
    vault.write("conn", cred)
    assert list(data) == [f"{CREDENTIAL_NAMESPACE}.gmail/conn"]
    assert vault.read("conn") == cred
    vault.delete("conn")
    vault.delete("conn")
    with pytest.raises(GmailError):
        vault.read("conn")
    assert not data


def test_missing_configuration_and_env_precedence(monkeypatch, tmp_path):
    monkeypatch.delenv("TASKMIND_GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("TASKMIND_GOOGLE_CLIENT_SECRET", raising=False)
    provider = GmailProvider(
        settings=GoogleSettings(_env_file=None), vault=WindowsVault()
    )
    assert provider.unavailable_reason
    config = tmp_path / "test.env"
    config.write_text(
        "TASKMIND_GOOGLE_CLIENT_ID=from-file\nTASKMIND_GOOGLE_CLIENT_SECRET=fixture\n",
        encoding="utf8",
    )
    monkeypatch.setenv("TASKMIND_GOOGLE_CLIENT_ID", "from-env")
    settings = GoogleSettings(_env_file=config)
    assert settings.client_id == "from-env"
    assert settings.client_secret.get_secret_value() == "fixture"
    assert "fixture" not in repr(settings)
