"""QQ Mail via IMAP EXAMINE and BODY.PEEK. No body, mailbox writes or SMTP."""

from __future__ import annotations

import asyncio
import imaplib
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime

from .gmail import Guard
from .gmail_match import CHECK_HEADERS, PICK_HEADERS, _address, candidate, match_thread
from .gmail_oauth import GmailError
from .qqmail_auth import PENDING, Login, QQVault, open_mailbox

_SETUP = "请在本机桌面输入 QQ 邮箱地址和客户端授权码"
_SENT = '"Sent Messages"'
_LIMIT = 20
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
_INCOMPLETE = "QQ 邮箱返回的记录不完整，暂时无法核实"


def _number(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,9}", value)) and int(value) < 2**32


def _fields(headers: tuple[str, ...]) -> str:
    names = " ".join(headers).upper()
    return f"(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS ({names})])"


def _messages(parts: list, validity: str, *, sent: bool, limit: int) -> list[dict]:
    rows = {}
    for index, item in enumerate(parts):
        if not isinstance(item, tuple):
            continue
        info, literal = item
        if index + 1 < len(parts) and isinstance(parts[index + 1], bytes):
            info += b" " + parts[index + 1]
        uid = re.search(rb"\bUID (\d+)\b", info, re.IGNORECASE)
        date = re.search(rb'INTERNALDATE "([^"]+)"', info, re.IGNORECASE)
        if not uid or not date or len(literal) > 65536 or len(rows) >= limit:
            raise GmailError(_INCOMPLETE)
        key = uid[1].decode("ascii")
        if not _number(key) or key in rows:
            raise GmailError(_INCOMPLETE)
        stamp = parsedate_to_datetime(date[1].decode("ascii").replace("-", " ", 2))
        if stamp.tzinfo is None:
            raise GmailError(_INCOMPLETE)
        msg = BytesHeaderParser(policy=policy.default).parsebytes(literal)
        # UID namespaces are per folder. The group ID here only associates the
        # candidate set. A direct In-Reply-To match is required independently.
        rows[key] = {
            "id": f"sent_{key}" if sent else key,
            "threadId": validity,
            "internalDate": str(int(stamp.timestamp() * 1000)),
            "labelIds": ["SENT" if sent else "INBOX"],
            "payload": {
                "headers": [{"name": k, "value": str(v)} for k, v in msg.items()]
            },
        }
    return list(rows.values())


async def _call(guard: Guard, method, *args, **kwargs):
    await guard()
    status, data = await asyncio.to_thread(method, *args, **kwargs)
    await guard()
    if status != "OK" or not data:
        raise GmailError(_INCOMPLETE)
    return data


async def _inbox(conn, guard: Guard) -> tuple[int, str]:
    size = await _call(guard, conn.select, "INBOX", readonly=True)
    validity = conn.response("UIDVALIDITY")[1][0].decode("ascii")
    if not _number(validity):
        raise GmailError(_INCOMPLETE)
    return int(size[0]), validity


async def _replies(conn, guard: Guard, original: dict) -> tuple[list[dict], bool]:
    headers = {}
    for entry in original["payload"]["headers"]:
        key = entry["name"].lower()
        if key in headers:
            raise GmailError(_INCOMPLETE)
        headers[key] = entry["value"]
    recipient = _address(headers.get("reply-to", headers["from"]))
    if not re.fullmatch(r"[a-z0-9_.+%=-]+@[a-z0-9.-]+", recipient):
        raise GmailError("无法核实 QQ 邮箱回复地址")
    received = datetime.fromtimestamp(int(original["internalDate"]) / 1000, UTC)
    since = received - timedelta(days=1)
    date = f"{since.day:02}-{_MONTHS[since.month - 1]}-{since.year:04}"
    await _call(guard, conn.select, _SENT, readonly=True)
    # QQ can return the whole folder for HEADER In-Reply-To, even for an
    # impossible ID. Filter by date and recipient, then verify headers locally.
    records = await _call(
        guard, conn.uid, "SEARCH", None, "TO", f'"{recipient}"', "SINCE", date
    )
    if len(records) != 1 or not isinstance(records[0], bytes):
        raise GmailError(_INCOMPLETE)
    ids = records[0].decode("ascii").split()
    if not ids:
        return [], False
    if any(not _number(uid) for uid in ids) or len(set(ids)) != len(ids):
        raise GmailError(_INCOMPLETE)
    chosen = sorted(ids, key=int, reverse=True)[:_LIMIT]
    parts = await _call(
        guard, conn.uid, "FETCH", ",".join(chosen), _fields(CHECK_HEADERS)
    )
    replies = _messages(parts, original["threadId"], sent=True, limit=_LIMIT)
    if {m["id"] for m in replies} != {f"sent_{uid}" for uid in chosen}:
        raise GmailError(_INCOMPLETE)
    return replies, len(ids) > _LIMIT


class QQMailProvider:
    def __init__(self, *, vault: QQVault | None = None, recent_limit: int = 10):
        self._vault = vault or QQVault()
        self._windows = sys.platform == "win32" or vault is not None
        self._limit = max(1, min(recent_limit, 10))
        self._binding = asyncio.Lock()

    @property
    def unavailable_reason(self) -> str | None:
        if not self._windows:
            return "QQ 邮箱连接需要 Windows 凭据管理器"
        return None

    @property
    def needs_setup(self) -> bool:
        return self._vault.read(PENDING) is None

    async def authorize(self, cid: str, *, login: Login | None = None) -> str:
        async with self._binding:
            pending = self._vault.read(PENDING)
            if login is None:
                if pending is None:
                    raise GmailError(_SETUP)
                login = pending
            elif pending is not None:
                raise GmailError("已有待用的 QQ 邮箱配置，请刷新连接页面")

            def verify():
                with open_mailbox(login) as conn:
                    if conn.select("INBOX", readonly=True)[0] != "OK":
                        raise GmailError("无法只读打开 QQ 邮箱的收件箱")

            try:
                await asyncio.to_thread(verify)
            except (imaplib.IMAP4.error, OSError):
                raise GmailError("无法完成 QQ 邮箱登录验证，请重试") from None
            if self._vault.read(PENDING) != pending:
                raise GmailError("QQ 邮箱配置已变更，请重新连接")
            self._vault.write(cid, login)
            if self._vault.read(cid) != login:
                raise GmailError("无法确认本机 QQ 邮箱凭据")
            # 只有旧版命令行配置流程会读取消耗待用凭据。桌面直连不暂存。
            if pending is not None:
                self._vault.delete(PENDING)
            return login.account

    async def disconnect(self, cid: str) -> None:
        self._vault.delete(cid)

    @asynccontextmanager
    async def _session(self, cid: str, account: str, guard: Guard) -> AsyncIterator:
        await guard()
        login = self._vault.read(cid)
        if login is None or login.account != account:
            raise GmailError("QQ 邮箱凭据已失效，请重新连接", reauth=True)
        try:
            async with asyncio.timeout(45):
                conn = await asyncio.to_thread(open_mailbox, login)
                try:
                    yield conn
                    await guard()
                finally:
                    with suppress(imaplib.IMAP4.error, OSError):
                        await asyncio.to_thread(conn.logout)
        except (imaplib.IMAP4.error, OSError):
            raise GmailError("暂时无法读取 QQ 邮箱，请稍后重试") from None
        except (
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
            OverflowError,
        ):
            raise GmailError(_INCOMPLETE) from None

    async def recent(self, cid: str, account: str, guard: Guard) -> list[dict]:
        async with self._session(cid, account, guard) as conn:
            size, validity = await _inbox(conn, guard)
            if not size:
                return []
            seq = f"{max(1, size - self._limit + 1)}:{size}"
            parts = await _call(guard, conn.fetch, seq, _fields(PICK_HEADERS))
            rows = _messages(parts, validity, sent=False, limit=self._limit)
            if not rows:
                raise GmailError(_INCOMPLETE)
            rows.sort(key=lambda m: int(m["id"]), reverse=True)
            return [entry for row in rows if (entry := candidate(row))]

    async def observe(
        self, cid: str, account: str, target: str, anchor: str, guard: Guard
    ) -> dict:
        if not _number(target) or not _number(anchor):
            raise GmailError("QQ 邮箱的邮件引用无效，请重新选择")
        async with self._session(cid, account, guard) as conn:
            _, validity = await _inbox(conn, guard)
            if target != validity:
                raise GmailError("QQ 邮箱收件箱标识已变化，请重新选择邮件")
            parts = await _call(
                guard, conn.uid, "FETCH", anchor, _fields(CHECK_HEADERS)
            )
            rows = _messages(parts, validity, sent=False, limit=1)
            if len(rows) != 1 or rows[0]["id"] != anchor:
                raise GmailError("找不到指定的 QQ 邮箱来信，请重新选择")
            replies, truncated = await _replies(conn, guard, rows[0])
            verdict = match_thread(
                {"id": validity, "messages": rows + replies},
                account,
                validity,
                anchor,
                now=datetime.now(UTC),
            )
            if verdict["status"] == "satisfied":
                verdict["reason"] = "QQ 邮箱已发送中查见对应的直接回复"
            elif truncated:
                raise GmailError("匹配的发件超过 20 封，本次无法完整核实")
            elif verdict["status"] == "unsatisfied":
                verdict["reason"] = "QQ 邮箱已发送中未查见对应的直接回复"
            return verdict
