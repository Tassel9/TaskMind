"""QQ Mail uses a client authorization code, never the user's QQ password."""

from __future__ import annotations

import imaplib
import re
import ssl
import sys
from dataclasses import dataclass

from app.paths import CREDENTIAL_NAMESPACE

from .gmail_oauth import GmailError

PENDING = "pending"
_PREFIX = CREDENTIAL_NAMESPACE + ".qqmail/"


@dataclass(frozen=True, repr=False)
class Login:
    account: str
    code: str

    def __post_init__(self):
        if not re.fullmatch(r"[a-z0-9._-]{1,64}@qq\.com", self.account):
            raise GmailError("请输入有效的 @qq.com 邮箱地址")
        if not re.fullmatch(r"[A-Za-z0-9]{12,64}", self.code):
            raise GmailError("请使用 QQ 邮箱为第三方客户端生成的授权码")


class QQVault:
    """The pending login is claimed once by a new desktop connection."""

    def read(self, cid: str) -> Login | None:
        try:
            import win32cred

            row = win32cred.CredRead(_PREFIX + cid, win32cred.CRED_TYPE_GENERIC)
            code = row["CredentialBlob"]
            if isinstance(code, bytes):
                code = code.decode("utf-16-le")
            return Login(row["UserName"], code)
        except Exception as exc:
            if getattr(exc, "winerror", None) == 1168:
                return None
            raise GmailError("无法读取本机 QQ 邮箱凭据", reauth=True) from None

    def write(self, cid: str, login: Login) -> None:
        try:
            import win32cred

            win32cred.CredWrite(
                {
                    "Type": win32cred.CRED_TYPE_GENERIC,
                    "TargetName": _PREFIX + cid,
                    "UserName": login.account,
                    "CredentialBlob": login.code,
                    "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
                }
            )
        except Exception:
            raise GmailError(
                "保存 QQ 邮箱凭据失败，请检查 Windows 凭据管理器"
            ) from None

    def delete(self, cid: str) -> None:
        try:
            import win32cred

            win32cred.CredDelete(_PREFIX + cid, win32cred.CRED_TYPE_GENERIC)
        except Exception as exc:
            if getattr(exc, "winerror", None) != 1168:
                raise GmailError("清理 QQ 邮箱凭据失败，请重试") from None


def open_mailbox(login: Login) -> imaplib.IMAP4_SSL:
    try:
        conn = imaplib.IMAP4_SSL(
            "imap.qq.com", 993, ssl_context=ssl.create_default_context(), timeout=10
        )
    except (OSError, imaplib.IMAP4.error):
        raise GmailError("暂时无法连接 QQ 邮箱，请检查网络") from None
    try:
        conn.login(login.account, login.code)
        return conn
    except (OSError, imaplib.IMAP4.abort):
        conn.shutdown()
        raise GmailError("QQ 邮箱连接中断，请稍后重试") from None
    except imaplib.IMAP4.error:
        conn.shutdown()
        raise GmailError(
            "QQ 邮箱登录未通过，请检查 IMAP 服务和授权码", reauth=True
        ) from None


def configure(login: Login) -> None:
    if sys.platform != "win32":
        raise GmailError("QQ 邮箱连接需要 Windows 凭据管理器")
    vault = QQVault()
    if vault.read(PENDING) is not None:
        raise GmailError("已有待连接的 QQ 邮箱，请先完成连接或清除待用凭据")
    try:
        with open_mailbox(login) as conn:
            if conn.select("INBOX", readonly=True)[0] != "OK":
                raise GmailError("QQ 邮箱未允许只读打开收件箱")
    except (imaplib.IMAP4.error, OSError):
        raise GmailError("未能完成收件箱只读验证，请稍后重试") from None
    vault.write(PENDING, login)
    if vault.read(PENDING) != login:
        raise GmailError("QQ 邮箱凭据回读验证失败")
