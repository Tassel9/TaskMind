"""Google desktop consent through the system browser and a short-lived IPv4 listener."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import sys
import webbrowser
from collections.abc import Callable
from dataclasses import asdict, dataclass
from urllib.parse import parse_qs, urlencode, urlsplit

from app.paths import CREDENTIAL_NAMESPACE

METADATA = "https://www.googleapis.com/auth/gmail.metadata"
SCOPES = ("openid", "email", METADATA)


class GmailError(Exception):
    """Only caller-safe messages cross the service boundary."""

    def __init__(self, message: str, *, reauth: bool = False):
        super().__init__(message)
        self.reauth = reauth


@dataclass(frozen=True, repr=False)
class Credential:
    client_id: str
    subject: str
    account: str
    refresh_token: str


class WindowsVault:
    """One atomic credential per local connection. Access tokens live in memory."""

    _prefix = CREDENTIAL_NAMESPACE + ".gmail/"

    def read(self, connection_id: str) -> Credential:
        try:
            import win32cred

            stored = win32cred.CredRead(
                self._prefix + connection_id, win32cred.CRED_TYPE_GENERIC
            )
            blob = stored["CredentialBlob"]
            if isinstance(blob, bytes):
                blob = blob.decode("utf-16-le")
            cred = Credential(**json.loads(blob))
            if not all(isinstance(s, str) and s for s in asdict(cred).values()):
                raise ValueError
            return cred
        except Exception:
            raise GmailError("Gmail 凭据不可用，请重新连接", reauth=True) from None

    def write(self, connection_id: str, cred: Credential) -> None:
        try:
            import win32cred

            win32cred.CredWrite(
                {
                    "Type": win32cred.CRED_TYPE_GENERIC,
                    "TargetName": self._prefix + connection_id,
                    "UserName": connection_id,
                    # pywin32 CredWrite takes text, CredRead returns UTF-16LE.
                    "CredentialBlob": json.dumps(asdict(cred), separators=(",", ":")),
                    "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
                }
            )
        except Exception:
            raise GmailError("无法保存 Gmail 凭据，请重新连接", reauth=True) from None

    def delete(self, connection_id: str) -> None:
        if sys.platform != "win32":
            raise GmailError("请在原 Windows 用户下断开 Gmail 连接")
        try:
            import win32cred

            win32cred.CredDelete(
                self._prefix + connection_id, win32cred.CRED_TYPE_GENERIC
            )
        except Exception as exc:
            if getattr(exc, "winerror", None) != 1168:
                raise GmailError("Gmail 本地凭据清理失败，请重试") from None


async def consent(
    client_id: str,
    *,
    open_browser: Callable[[str], bool] = webbrowser.open,
    timeout: float = 120,
) -> dict[str, str]:
    """Return the one-time token exchange parameters, never the browser URL."""
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    done = asyncio.get_running_loop().create_future()
    clients: set[asyncio.StreamWriter] = set()

    async def callback(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        clients.add(writer)
        try:
            async with asyncio.timeout(3):
                request = await reader.readuntil(b"\r\n\r\n")
                first, *headers = request.decode("ascii").split("\r\n")
                method, target, _ = first.split(" ")
                url = urlsplit(target)
                hosts = [
                    h.split(":", 1)[1].strip()
                    for h in headers
                    if h.lower().startswith("host:")
                ]
                if (
                    method != "GET"
                    or url.path != "/oauth2/callback"
                    or url.netloc
                    or url.scheme
                    or hosts != [address]
                    or done.done()
                ):
                    return
                query = parse_qs(url.query, max_num_fields=24, keep_blank_values=True)
                states = query.get("state", [])
                codes = query.get("code", [])
                if len(states) != 1 or not secrets.compare_digest(states[0], state):
                    return
                ok = len(codes) == 1 and bool(codes[0]) and "error" not in query
                done.set_result(codes[0] if ok else None)
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
                    b"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
                    b"Connection: close\r\n\r\n"
                    b"Return to TaskMind. You can close this tab."
                )
                await writer.drain()
        except (
            OSError,
            ValueError,
            TypeError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            pass
        finally:
            writer.close()
            clients.discard(writer)

    try:
        server = await asyncio.start_server(callback, "127.0.0.1", 0, limit=16384)
    except OSError:
        raise GmailError("无法启动本机 Gmail 授权回调") from None
    try:
        address = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
        redirect = f"http://{address}/oauth2/callback"
        query = urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect,
                "response_type": "code",
                "scope": " ".join(SCOPES),
                "state": state,
                "access_type": "offline",
                "prompt": "select_account consent",
                "code_challenge_method": "S256",
                "code_challenge": challenge.decode().rstrip("="),
            }
        )
        url = "https://accounts.google.com/o/oauth2/v2/auth?" + query
        async with asyncio.timeout(timeout):
            if not await asyncio.to_thread(open_browser, url):
                raise GmailError("无法打开系统浏览器，请检查默认浏览器")
            code = await done
        if not code:
            raise GmailError("未获 Gmail 授权，已取消连接")
        return {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
            "code_verifier": verifier,
        }
    except TimeoutError:
        raise GmailError("Gmail 授权超时，请重新连接") from None
    except (OSError, webbrowser.Error):
        raise GmailError("无法打开系统浏览器") from None
    finally:
        server.close()
        for writer in clients:
            writer.close()
        await server.wait_closed()
