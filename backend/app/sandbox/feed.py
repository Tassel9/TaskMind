"""Fetch one preconfigured HTTPS resource without giving a script network access."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from app.paths import CREDENTIAL_NAMESPACE
from app.run_scope import ensure_active

from .errors import SandboxPolicyError

_MAX_BODY = 1 << 20
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_ENDPOINT = re.compile(
    rf"https://(?:{_LABEL}\.)+[a-z]{{2,63}}(?:/[A-Za-z0-9_~-][A-Za-z0-9_.~-]*)*/?"
)


@dataclass(frozen=True)
class Feed:
    url: str
    auth: str

    def __post_init__(self):
        if (
            self.auth not in {"none", "bearer"}
            or len(self.url) > 512
            or not _ENDPOINT.fullmatch(self.url)
        ):
            raise ValueError("invalid sandbox feed configuration")


def configured_feed() -> Feed | None:
    if os.name != "nt":
        return None
    url = os.environ.get("TASKMIND_SANDBOX_FEED_URL")
    if not url:
        return None
    try:
        return Feed(url, os.environ.get("TASKMIND_SANDBOX_FEED_AUTH", "none"))
    except ValueError:
        return None  # Do not log malformed URLs, even on startup.


def _credential(url: str) -> str:
    from app.model_settings.secrets import WindowsCredentialSecretStore

    class FeedCredentials(WindowsCredentialSecretStore):
        service = CREDENTIAL_NAMESPACE + ".sandbox-feed"

    key = hashlib.sha256(url.encode("ascii")).hexdigest()
    value = FeedCredentials().get(key)
    if not value or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,4096}=*", value):
        raise ValueError("missing or invalid feed credential")
    return value


async def _destination(host: str) -> str:
    answers = await asyncio.get_running_loop().getaddrinfo(
        host, 443, type=socket.SOCK_STREAM
    )
    addresses = [ipaddress.ip_address(row[4][0]) for row in answers]
    for ip in addresses:
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or (
                ip.version == 6
                and (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.scope_id)
            )
        ):
            raise ValueError("network address denied")
    if not addresses:
        raise ValueError("missing network address")
    # Use the checked numeric destination for the TCP connection. Keep the
    # original hostname for both the HTTP Host field and TLS verification.
    ip = min(addresses, key=lambda addr: addr.version)
    return f"[{ip}]" if ip.version == 6 else str(ip)


def _object(pairs):
    result = {}
    for name, value in pairs:
        if name in result or re.search(
            r"token|secret|password|authorization|api[_-]?key|cookie|credential",
            name,
            re.IGNORECASE,
        ):
            raise ValueError("ambiguous or sensitive response")
        result[name] = value
    return result


def _verified_json(data: bytes, token: str | None) -> bytes:
    payload = json.loads(data.decode("utf-8"), object_pairs_hook=_object)
    if not isinstance(payload, (dict, list)):
        raise ValueError("expected a JSON object or array")
    normalized = json.dumps(payload, allow_nan=False, ensure_ascii=False)
    if token and (token in normalized or token.encode() in data):
        raise ValueError("credential echo")
    return data


def _tls_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    return context


async def _read(feed: Feed) -> bytes:
    parts = urlsplit(feed.url)
    host = parts.hostname
    address = await _destination(host)
    tls = await asyncio.to_thread(_tls_context)
    ensure_active()
    headers = {
        "Host": host,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    }
    token = None
    if feed.auth == "bearer":
        token = await asyncio.to_thread(_credential, feed.url)
        headers["Authorization"] = "Bearer " + token
    async with httpx.AsyncClient(
        verify=tls, trust_env=False, follow_redirects=False, timeout=5
    ) as client:
        ensure_active()
        async with client.stream(
            "GET",
            f"https://{address}{parts.path or '/'}",
            headers=headers,
            extensions={"sni_hostname": host},
        ) as response:
            if (
                response.status_code != 200
                or response.headers.get("content-encoding", "identity") != "identity"
                or response.headers.get("content-type", "").split(";")[0].lower()
                != "application/json"
            ):
                raise ValueError("invalid feed response")
            data = bytearray()
            async for chunk in response.aiter_raw():
                ensure_active()
                if len(data) + len(chunk) > _MAX_BODY:
                    raise ValueError("feed response too large")
                data.extend(chunk)
            return _verified_json(bytes(data), token)


async def read_feed(feed: Feed) -> bytes:
    try:
        ensure_active()
        async with asyncio.timeout(10):
            return await _read(feed)
    except Exception:
        # Provider errors, parser diagnostics and request objects can hold
        # private headers or data. Never include them in the tool result.
        raise SandboxPolicyError("sandbox feed read refused or unavailable") from None
