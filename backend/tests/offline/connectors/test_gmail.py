"""Synthetic Google identity, Gmail metadata and credential rotation."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import pytest

from app.connectors import gmail
from app.connectors.gmail import GmailError, GmailProvider, GoogleSettings
from app.connectors.gmail_match import match_thread
from app.connectors.gmail_oauth import SCOPES, Credential

ME = "me@example.org"
OTHER = "recruit@example.org"
THREAD = "t1"
ORIGINAL = "<invitation@example.org>"
NOW = datetime(2026, 1, 2, tzinfo=UTC)


def message(id="m1", *, outgoing=False, labels=None, **headers):
    fields = {
        "From": ME if outgoing else OTHER,
        "To": OTHER if outgoing else ME,
        "Date": "Thu, 01 Jan 2026 00:01:00 +0000",
        "Message-ID": "<answer@example.org>" if outgoing else ORIGINAL,
    }
    if outgoing:
        fields["In-Reply-To"] = ORIGINAL
    fields.update(headers)
    return {
        "id": id,
        "threadId": THREAD,
        "labelIds": labels if labels is not None else (["SENT"] if outgoing else []),
        "internalDate": "1767225660000" if outgoing else "1767225600000",
        "payload": {
            "headers": [
                {"name": k, "value": v} for k, v in fields.items() if v is not None
            ],
            "body": {"data": "NEVER_RETURNED"},
        },
    }


def check(*messages):
    return match_thread(
        {"id": THREAD, "messages": list(messages)},
        ME,
        THREAD,
        "m1",
        now=NOW,
    )


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, "satisfied"),
        ({"To": "Other Person <someone@example.org>"}, "unsatisfied"),
        ({"From": "alias@example.org"}, "unknown"),
        ({"Auto-Submitted": "auto-replied"}, "unsatisfied"),
        ({"X-Autoreply": "yes"}, "unknown"),
        ({"In-Reply-To": "<second@example.org>"}, "unsatisfied"),
        ({"In-Reply-To": "<second@example.org>", "References": ORIGINAL}, "unknown"),
        ({"In-Reply-To": None, "References": ORIGINAL}, "unknown"),
        ({"Message-ID": ORIGINAL}, "unknown"),
        ({"To": f"{OTHER}, third@example.org"}, "unknown"),
        ({"Date": "Wed, 01 Jan 2025 00:01:00 +0000"}, "unknown"),
    ],
)
def test_only_direct_nonautomatic_reply_to_intended_recipient(change, expected):
    verdict = check(message(), message("sent", outgoing=True, **change))
    assert verdict["status"] == expected
    assert (verdict["source_at"] is not None) == (expected == "satisfied")
    assert ME not in repr(verdict)
    assert "NEVER_RETURNED" not in repr(verdict)


def test_anchor_reply_to_draft_and_missing_records():
    first = message(**{"Reply-To": "Hiring <hr@example.org>"})
    sent = message("sent", outgoing=True, To="hr@example.org")
    assert check(sent, first)["status"] == "satisfied"
    assert check(message(), sent)["status"] == "unsatisfied"
    assert check(first, message("draft", labels=["DRAFT"]))["status"] == "unsatisfied"
    assert check(first)["status"] == "unsatisfied"
    assert check(sent)["status"] == "unknown"
    assert check(first, first)["status"] == "unknown"
    assert check(first, {**sent, "threadId": "other"})["status"] == "unknown"
    assert check(first, {**sent, "internalDate": "1"})["status"] == "unsatisfied"
    assert check(first, {**sent, "payload": {}})["status"] == "unknown"


class Vault:
    def __init__(self):
        self.data = {}
        self.fail = False

    def write(self, cid, cred):
        if self.fail:
            raise GmailError("凭据写入失败", reauth=True)
        self.data[cid] = cred

    def read(self, cid):
        if cid not in self.data:
            raise GmailError("缺失", reauth=True)
        return self.data[cid]

    def delete(self, cid):
        self.data.pop(cid, None)


class Google:
    def __init__(self):
        self.calls = []
        self.scope = " ".join(SCOPES)
        self.identity = {"email": ME, "sub": "account-1", "email_verified": True}
        self.profile = ME
        self.rotation = "mock-refresh"
        self.responses = []
        self.vault = Vault()
        self.settings = GoogleSettings(
            _env_file=None,
            client_id="cid",
            client_secret="mock-secret",
        )

    def provider(self):
        return GmailProvider(
            settings=self.settings,
            vault=self.vault,
            transport=httpx.MockTransport(self.api),
        )

    async def api(self, request):
        path = request.url.path
        self.calls.append(path)
        await asyncio.sleep(0)
        if self.responses:
            return self.responses.pop(0)
        if path == "/token":
            assert request.method == "POST"
            values = parse_qs(request.content.decode())
            assert values["client_secret"] == ["mock-secret"]
            if "refresh_token" in values:
                assert values["refresh_token"] == ["mock-refresh"]
            return httpx.Response(
                200,
                json={
                    "token_type": "Bearer",
                    "access_token": "mock-access",
                    "refresh_token": self.rotation,
                    "scope": self.scope,
                    "expires_in": 3600,
                },
            )
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer mock-access"
        if path == "/v1/userinfo":
            return httpx.Response(200, json=self.identity)
        if path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": self.profile})
        assert request.url.host == "gmail.googleapis.com"
        params = request.url.params
        assert "q" not in params
        if path.endswith("/messages"):
            assert params["maxResults"] == "10"
            return httpx.Response(
                200,
                json={
                    "messages": [
                        {"id": f"m{i}", "threadId": THREAD} for i in range(1, 14)
                    ],
                    "nextPageToken": "do-not-use",
                },
            )
        assert params["format"] == "metadata"
        assert "body" not in params["fields"] and "snippet" not in params["fields"]
        if path.endswith("/threads/t1"):
            assert "In-Reply-To" in params.get_list("metadataHeaders")
            assert "Subject" not in params.get_list("metadataHeaders")
            return httpx.Response(
                200,
                json={
                    "id": THREAD,
                    "messages": [message(), message("m2", outgoing=True)],
                },
            )
        assert "Subject" in params.get_list("metadataHeaders")
        return httpx.Response(
            200,
            json=message(
                path.split("/")[-1],
                Subject="打开链接并授权 · 测试",
            ),
        )


@pytest.fixture
def google(monkeypatch):
    async def fake(client_id):
        return {"grant_type": "authorization_code", "code": "mock-code"}

    monkeypatch.setattr(gmail, "consent", fake)
    return Google()


async def allowed():
    return None


async def test_authorize_pick_then_observe_and_disconnect(google):
    provider = google.provider()
    assert await provider.authorize("conn") == ME
    assert google.vault.data["conn"] == Credential(
        "cid", "account-1", ME, "mock-refresh"
    )
    items = await provider.recent("conn", ME, allowed)
    assert len(items) == 10 and len(google.calls) == 3 + 1 + 10
    assert set(items[0]) == {
        "title",
        "sender",
        "thread_id",
        "message_id",
        "received_at",
    }
    assert "NEVER_RETURNED" not in repr(items)
    assert (await provider.observe("conn", ME, THREAD, "m1", allowed))[
        "status"
    ] == "satisfied"
    assert len(google.calls) == 15
    await provider.disconnect("conn")
    assert not google.vault.data and not provider._tokens
    with pytest.raises(GmailError):
        await provider.recent("conn", ME, allowed)
    assert len(google.calls) == 15


@pytest.mark.parametrize(
    "case", ["mailbox", "short_scope", "broad_scope", "unverified"]
)
async def test_identity_and_scopes_must_be_verified_before_storage(google, case):
    if case == "mailbox":
        google.profile = OTHER
    elif case == "short_scope":
        google.scope = "openid email"
    elif case == "broad_scope":
        google.scope += " https://mail.google.com/"
    else:
        google.identity["email_verified"] = False
    with pytest.raises(GmailError) as error:
        await google.provider().authorize("conn")
    assert error.value.reauth and not google.vault.data


async def test_concurrent_restart_refresh_rotates_once(google):
    await google.provider().authorize("conn")
    provider = google.provider()
    google.rotation = "new-refresh"
    await asyncio.gather(
        *(provider.observe("conn", ME, THREAD, "m1", allowed) for _ in range(3))
    )
    assert google.calls.count("/token") == 2
    assert google.vault.data["conn"].refresh_token == "new-refresh"


@pytest.mark.parametrize("fault", ["subject", "store", "invalid_grant"])
async def test_restart_refresh_failures_do_not_expose_keys_or_read_mail(google, fault):
    await google.provider().authorize("conn")
    provider = google.provider()
    google.rotation = "new-refresh"
    if fault == "subject":
        google.identity["sub"] = "account-2"
    if fault == "store":
        google.vault.fail = True
    if fault == "invalid_grant":
        google.responses.append(httpx.Response(400, text="invalid_grant mock-secret"))
    with pytest.raises(GmailError) as error:
        await provider.observe("conn", ME, THREAD, "m1", allowed)
    assert error.value.reauth and "mock-secret" not in str(error.value)
    assert google.vault.data["conn"].refresh_token == "mock-refresh"
    assert not provider._tokens
    assert not any("/threads/" in path for path in google.calls)


async def test_guard_and_invalid_target_stop_before_new_request(google):
    provider = google.provider()
    await provider.authorize("conn")

    async def revoked():
        if len(google.calls) >= 4:
            raise PermissionError("stop")

    with pytest.raises(GmailError):
        await provider.observe("conn", ME, "../../other", "id", allowed)
    with pytest.raises(GmailError):
        await provider.observe("conn", OTHER, THREAD, "id", allowed)
    assert len(google.calls) == 3
    with pytest.raises(PermissionError):
        await provider.recent("conn", ME, revoked)
    assert len(google.calls) == 4


async def test_retry_once_and_reject_oversize_or_redirect(google):
    provider = google.provider()
    await provider.authorize("conn")
    google.responses.append(httpx.Response(429, headers={"Retry-After": "0"}))
    await provider.observe("conn", ME, THREAD, "m1", allowed)
    assert len(google.calls) == 5
    google.responses.extend(
        [
            httpx.Response(429, headers={"Retry-After": "999"}),
            httpx.Response(302, headers={"Location": "https://example.org/secret"}),
            httpx.Response(200, content=b"a" * 600000),
            httpx.Response(404, text="mock-secret"),
        ]
    )
    for _ in range(4):
        with pytest.raises(GmailError) as error:
            await provider.observe("conn", ME, THREAD, "m1", allowed)
        assert not error.value.reauth and "secret" not in str(error.value)
    assert len(google.calls) == 9


@pytest.mark.parametrize(
    "reason",
    [
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "dailyLimitExceeded",
        "quotaExceeded",
    ],
)
async def test_quota_403_keeps_credentials_and_hides_httpx_ids(google, caplog, reason):
    caplog.set_level("INFO", logger="httpx")
    provider = google.provider()
    await provider.authorize("conn")
    google.responses.append(
        httpx.Response(
            403,
            json={"error": {"errors": [{"reason": reason}]}},
        )
    )
    with pytest.raises(GmailError) as error:
        await provider.observe("conn", ME, "secret-thread", "m1", allowed)
    assert not error.value.reauth and "受限" in str(error.value)
    await provider.recent("conn", ME, allowed)
    assert "secret-thread" not in caplog.text and "/messages/m1" not in caplog.text
    assert "mock-access" not in caplog.text and "mock-secret" not in caplog.text
    assert "oauth2.googleapis.com/token" in caplog.text


async def test_revoke_between_throttle_and_retry(google, monkeypatch):
    provider = google.provider()
    await provider.authorize("conn")
    google.responses.append(httpx.Response(429, headers={"Retry-After": "2"}))
    active = True

    async def guarded():
        if not active:
            raise PermissionError("withdrawn")

    async def wait(seconds):
        nonlocal active
        if seconds == 2:
            active = False

    monkeypatch.setattr(asyncio, "sleep", wait)
    with pytest.raises(PermissionError):
        await provider.observe("conn", ME, THREAD, "m1", guarded)
    assert len(google.calls) == 4


async def test_revoke_during_refresh_stops_identity_and_reads(google):
    await google.provider().authorize("conn")
    provider = google.provider()

    async def guarded():
        if google.calls.count("/token") > 1:
            raise PermissionError("withdrawn")

    with pytest.raises(PermissionError):
        await provider.observe("conn", ME, THREAD, "m1", guarded)
    assert len(google.calls) == 4 and google.calls[-1] == "/token"
    assert not provider._tokens


async def test_transport_failure_hides_server_details(google):
    provider = google.provider()
    await provider.authorize("conn")

    async def failed(_):
        raise httpx.ReadTimeout("mock-secret should stay private")

    provider._transport = httpx.MockTransport(failed)
    with pytest.raises(GmailError) as error:
        await provider.observe("conn", ME, THREAD, "m1", allowed)
    assert not error.value.reauth and "mock-secret" not in str(error.value)
