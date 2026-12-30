"""Read-only Gmail connector. The service controls account and resource grants."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from weakref import WeakValueDictionary

import httpx
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from .gmail_match import CHECK_HEADERS, PICK_HEADERS, candidate, match_thread, valid_id
from .gmail_oauth import SCOPES, Credential, GmailError, WindowsVault, consent

__all__ = ["GmailError", "GmailProvider"]

Guard = Callable[[], Awaitable[None]]
_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
_TOKEN = "https://oauth2.googleapis.com/token"
_IDENTITY = "https://openidconnect.googleapis.com/v1/userinfo"
_FIELDS = "id,threadId,labelIds,internalDate,payload(headers(name,value))"


class _HideGmailURLs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # httpx INFO includes the full request URI with private resource IDs.
        return "https://gmail.googleapis.com/" not in record.getMessage()


logging.getLogger("httpx").addFilter(_HideGmailURLs())


def _deadline(seconds: float):
    def wrap(method):
        @wraps(method)
        async def bounded(*args, **kwargs):
            timeout = asyncio.timeout(seconds)
            try:
                async with timeout:
                    return await method(*args, **kwargs)
            except TimeoutError:
                if not timeout.expired():
                    raise
                raise GmailError("Gmail 核对超时，请稍后重试") from None

        return bounded

    return wrap


def _quota_error(content: bytearray) -> bool:
    try:
        error = json.loads(content)["error"]
        return error.get("status") == "RESOURCE_EXHAUSTED" or any(
            item.get("reason")
            in {
                "rateLimitExceeded",
                "userRateLimitExceeded",
                "dailyLimitExceeded",
                "quotaExceeded",
                "sharingRateLimitExceeded",
            }
            for item in error.get("errors", [])
        )
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return False


class GoogleSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        env_file_encoding="utf-8",
        env_prefix="TASKMIND_GOOGLE_",
        extra="ignore",
    )
    client_id: str = ""
    client_secret: SecretStr = SecretStr("")


@dataclass(frozen=True, repr=False)
class _Access:
    token: str
    subject: str
    account: str
    expires: float


class GmailProvider:
    def __init__(
        self,
        *,
        settings: GoogleSettings | None = None,
        vault: WindowsVault | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings or GoogleSettings()
        self._vault = vault or WindowsVault()
        self._transport = transport
        self._tokens: dict[str, _Access] = {}
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.unavailable_reason = None
        if sys.platform != "win32" and vault is None:
            self.unavailable_reason = "Gmail 连接需要 Windows 凭据管理器"
        elif not (
            self._settings.client_id.strip()
            and self._settings.client_secret.get_secret_value().strip()
        ):
            self.unavailable_reason = (
                "请为本地服务配置 Google 桌面应用的 TASKMIND_GOOGLE_CLIENT_ID "
                "和 TASKMIND_GOOGLE_CLIENT_SECRET，然后重启服务"
            )

    def _client(self) -> httpx.AsyncClient:
        if self.unavailable_reason:
            raise GmailError(self.unavailable_reason)
        return httpx.AsyncClient(
            timeout=10,
            transport=self._transport,
            follow_redirects=False,
        )

    async def _request(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        guard: Guard | None,
        token: str | None = None,
        form: dict | None = None,
        params: dict | None = None,
    ) -> dict:
        """Keep provider responses, auth codes and URLs out of errors."""
        for attempt in range(2):
            if guard:
                await guard()
            try:
                async with (
                    asyncio.timeout(15),
                    client.stream(
                        "POST" if form else "GET",
                        url,
                        params=params,
                        data=form,
                        headers={
                            "Accept-Encoding": "identity",
                            **({"Authorization": f"Bearer {token}"} if token else {}),
                        },
                    ) as response,
                ):
                    status = response.status_code
                    retry = response.headers.get("Retry-After", "")
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > 512 * 1024:
                            raise GmailError("响应过大，无法完整核实 Gmail 记录")
                        content.extend(chunk)
            except (httpx.HTTPError, OSError, TimeoutError, UnicodeError):
                raise GmailError("暂时无法连接 Google 服务，请检查网络后重试") from None
            if guard:
                await guard()
            if status == 429 or (status == 403 and _quota_error(content)):
                if not attempt and retry in {"0", "1", "2"}:
                    await asyncio.sleep(int(retry))
                    continue
                raise GmailError("Gmail 请求受限，请稍后重试")
            if status in (401, 403):
                raise GmailError("Google 账号授权已失效或权限不足", reauth=True)
            if status == 404:
                raise GmailError("无法找到指定的 Gmail 邮件或会话")
            if status == 400 and form:
                raise GmailError("Google 授权未生效，请重新连接", reauth=True)
            if status != 200:
                raise GmailError("Google 服务未能完成本次核对")
            try:
                payload = json.loads(content)
                if not isinstance(payload, dict):
                    raise ValueError
                return payload
            except (ValueError, RecursionError):
                raise GmailError("Google 服务返回格式异常") from None
        raise AssertionError

    async def _exchange(
        self,
        client: httpx.AsyncClient,
        form: dict,
        guard: Guard | None,
        previous: Credential | None = None,
    ) -> tuple[Credential, _Access]:
        client_id = self._settings.client_id
        data = await self._request(
            client,
            _TOKEN,
            guard=guard,
            form={
                **form,
                "client_id": client_id,
                "client_secret": self._settings.client_secret.get_secret_value(),
            },
        )
        # RFC 6749 permits an unchanged scope to be omitted when refreshing.
        if "scope" in data or not previous:
            scope = str(data.get("scope", "")).replace(
                "https://www.googleapis.com/auth/userinfo.email",
                "email",
            )
            if set(scope.split()) != set(SCOPES):
                raise GmailError("Google 实际授权范围与只读要求不符", reauth=True)
        token = data.get("access_token")
        refresh = data.get(
            "refresh_token", previous.refresh_token if previous else None
        )
        ttl = data.get("expires_in")
        if (
            not isinstance(token, str)
            or not token
            or not token.isprintable()
            or not isinstance(refresh, str)
            or not refresh
            or not isinstance(ttl, int)
            or ttl <= 0
            or ttl > 86400
            or str(data.get("token_type", "")).lower() != "bearer"
        ):
            raise GmailError("Google 未授予可用的离线访问权限", reauth=True)
        expires = time.monotonic() + ttl - 60
        identity = await self._request(client, _IDENTITY, guard=guard, token=token)
        subject = identity.get("sub")
        address = identity.get("email")
        if (
            not isinstance(subject, str)
            or not subject
            or len(subject) > 255
            or not isinstance(address, str)
            or address.count("@") != 1
            or not address.isprintable()
            or len(address) > 254
            or identity.get("email_verified") is not True
        ):
            raise GmailError("无法核实 Google 账号身份", reauth=True)
        account = address.casefold()
        if previous and (previous.subject != subject or previous.account != account):
            raise GmailError("Google 账号已变化，请重新连接", reauth=True)
        profile = await self._request(
            client,
            _BASE + "/profile",
            guard=guard,
            token=token,
            params={"fields": "emailAddress"},
        )
        if str(profile.get("emailAddress", "")).casefold() != account:
            raise GmailError("Google 主体与实际邮箱不一致", reauth=True)
        return (
            Credential(client_id, subject, account, refresh),
            _Access(token, subject, account, expires),
        )

    @_deadline(160)
    async def authorize(self, connection_id: str) -> str:
        async with self._locks.setdefault(connection_id, asyncio.Lock()):
            async with self._client() as client:
                form = await consent(self._settings.client_id)
                cred, access = await self._exchange(client, form, None)
            # No await after the atomic write, so cancellation cannot orphan the key.
            self._vault.write(connection_id, cred)
            self._tokens[connection_id] = access
            return cred.account

    async def _access(
        self,
        client: httpx.AsyncClient,
        connection_id: str,
        account: str,
        guard: Guard,
    ) -> str:
        async with self._locks.setdefault(connection_id, asyncio.Lock()):
            await guard()
            cred = self._vault.read(connection_id)
            if (
                cred.client_id != self._settings.client_id
                or cred.account != account.casefold()
            ):
                raise GmailError("Gmail 账号与连接不匹配", reauth=True)
            cached = self._tokens.get(connection_id)
            if (
                cached
                and cached.subject == cred.subject
                and cached.account == cred.account
                and cached.expires > time.monotonic()
            ):
                return cached.token
            self._tokens.pop(connection_id, None)
            updated, access = await self._exchange(
                client,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": cred.refresh_token,
                },
                guard,
                cred,
            )
            await guard()
            if updated != cred:
                self._vault.write(connection_id, updated)
            self._tokens[connection_id] = access
            return access.token

    @_deadline(45)
    async def recent(
        self,
        connection_id: str,
        account: str,
        guard: Guard,
    ) -> list[dict]:
        """Bounded temporary selection. No search, body, attachment or next page."""
        async with self._client() as client:
            token = await self._access(client, connection_id, account, guard)
            data = await self._request(
                client,
                _BASE + "/messages",
                guard=guard,
                token=token,
                params={"maxResults": 10, "fields": "messages(id,threadId)"},
            )
            items = data.get("messages", [])
            if not isinstance(items, list):
                raise GmailError("Gmail 邮件列表格式异常")
            choices = []
            for item in items[:10]:
                if not isinstance(item, dict) or not valid_id(item.get("id")):
                    continue
                message_id = item["id"]
                thread = item.get("threadId")
                if not valid_id(thread):
                    continue
                msg = await self._request(
                    client,
                    f"{_BASE}/messages/{message_id}",
                    token=token,
                    guard=guard,
                    params={
                        "format": "metadata",
                        "metadataHeaders": PICK_HEADERS,
                        "fields": _FIELDS,
                    },
                )
                if msg.get("id") == message_id and msg.get("threadId") == thread:
                    if choice := candidate(msg):
                        choices.append(choice)
            return choices

    @_deadline(45)
    async def observe(
        self,
        connection_id: str,
        account: str,
        thread_id: str,
        message_id: str,
        guard: Guard,
    ) -> dict:
        if not (valid_id(thread_id) and valid_id(message_id)):
            raise GmailError("Gmail 会话或邮件标识无效")
        async with self._client() as client:
            token = await self._access(client, connection_id, account, guard)
            data = await self._request(
                client,
                f"{_BASE}/threads/{thread_id}",
                token=token,
                guard=guard,
                params={
                    "format": "metadata",
                    "metadataHeaders": CHECK_HEADERS,
                    "fields": f"id,messages({_FIELDS})",
                },
            )
        await guard()
        return match_thread(data, account, thread_id, message_id, now=datetime.now(UTC))

    async def disconnect(self, connection_id: str) -> None:
        async with self._locks.setdefault(connection_id, asyncio.Lock()):
            self._tokens.pop(connection_id, None)
            self._vault.delete(connection_id)
