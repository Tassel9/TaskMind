"""Read-only Gmail evidence. Keep message content out of the result and logs."""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime
from email import policy
from email.errors import MessageError
from email.utils import parsedate_to_datetime
from typing import Any

PICK_HEADERS = ("From", "Subject", "Date")
CHECK_HEADERS = (
    "Message-ID",
    "In-Reply-To",
    "References",
    "Reply-To",
    "To",
    "Cc",
    "From",
    "Date",
    "Auto-Submitted",
    "Precedence",
    "X-Autoreply",
    "X-Autorespond",
    "Resent-From",
    "X-Forwarded-To",
)
_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_RFC_ID = re.compile(r"<[^<>\s@]+@[^<>\s@]+>")
_METADATA_ERRORS = (
    KeyError,
    TypeError,
    ValueError,
    AttributeError,
    IndexError,
    OSError,
    OverflowError,
    RecursionError,
    MessageError,
)


def valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _headers(message: dict, allowed: tuple[str, ...]) -> dict[str, str]:
    items = message["payload"]["headers"]
    if not isinstance(items, list):
        raise ValueError
    names = {name.lower() for name in allowed}
    result = {}
    for item in items:
        key = item["name"].lower()
        if key not in names:
            continue
        value = item["value"]
        if key in result or not isinstance(value, str) or len(value) > 8192:
            raise ValueError
        value = re.sub(r"\r?\n[ \t]+", " ", value).strip()
        if any(char in value for char in "\r\n\x00"):
            raise ValueError
        result[key] = value
    return result


def _address(value: str) -> str:
    # Require one unambiguous mailbox, not a substring or a display name.
    parsed = policy.default.header_factory("To", value)
    if parsed.defects or len(parsed.addresses) != 1:
        raise ValueError
    addr = parsed.addresses[0]
    if not addr.domain or not addr.username:
        raise ValueError
    return addr.addr_spec.casefold()


def _time(message: dict) -> datetime:
    value = str(message["internalDate"])
    if not value.isdigit() or not 1 <= len(value) <= 14:
        raise ValueError
    return datetime.fromtimestamp(int(value) / 1000, UTC)


def _display(value: str, limit: int) -> str:
    return "".join(c for c in value if unicodedata.category(c)[0] != "C")[:limit]


def candidate(message: dict) -> dict[str, str] | None:
    """Temporary chooser entry, never return payload, snippets or attachments."""
    try:
        if set(message.get("labelIds", ())) & {"SENT", "DRAFT", "TRASH", "SPAM"}:
            return None
        headers = _headers(message, PICK_HEADERS)
        return {
            "message_id": message["id"],
            "thread_id": message["threadId"],
            "title": _display(headers.get("subject", ""), 160) or "（无主题）",
            "sender": _display(_address(headers["from"]), 254),
            "received_at": _time(message).isoformat(),
        }
    except _METADATA_ERRORS:
        return None


def _result(status: str, reason: str, when: datetime | None = None) -> dict[str, Any]:
    return {
        "status": status,
        "reason": reason,
        "source_at": when.isoformat() if when else None,
    }


def _check_reply(
    message: dict,
    headers: dict[str, str],
    *,
    account: str,
    recipient: str,
    anchor: str,
    received: datetime,
    now: datetime,
) -> str:
    if headers.get("in-reply-to") != anchor:
        return "unclear" if anchor in headers.get("references", "") else "other"
    sender = _address(headers["from"])
    if sender != account:
        # Primary mailbox verified through OAuth. A send-as alias is unverified.
        return "unclear"
    if _address(headers["to"]) != recipient:
        return "unclear" if headers.get("cc") else "other"
    if headers.get("auto-submitted", "no").lower() != "no":
        return "other"
    if any(
        key in headers
        for key in (
            "x-autoreply",
            "x-autorespond",
            "resent-from",
            "x-forwarded-to",
            "precedence",
        )
    ):
        return "unclear"
    sent = _time(message)
    # Imported messages can also carry SENT. Reject inconsistent timestamps.
    stated = parsedate_to_datetime(headers["date"])
    if (
        stated.tzinfo is None
        or abs((sent - stated).total_seconds()) > 300
        or sent > now
        or sent <= received
    ):
        return "unclear"
    if not _RFC_ID.fullmatch(headers.get("message-id", "")):
        return "unclear"
    return "match"


def _match(
    data: dict,
    account: str,
    thread_id: str,
    message_id: str,
    now: datetime,
) -> dict:
    if data["id"] != thread_id or not isinstance(data["messages"], list):
        raise ValueError
    messages = data["messages"]
    by_id = {}
    for msg in messages:
        if (
            not valid_id(msg["id"])
            or msg["threadId"] != thread_id
            or msg["id"] in by_id
        ):
            raise ValueError
        labels = msg.get("labelIds", [])
        if not isinstance(labels, list) or not all(isinstance(s, str) for s in labels):
            raise ValueError
        by_id[msg["id"]] = msg
    original = by_id[message_id]
    if set(original.get("labelIds", [])) & {"SENT", "DRAFT", "TRASH", "SPAM"}:
        raise ValueError
    received = _time(original)
    headers = _headers(original, CHECK_HEADERS)
    anchor = headers["message-id"]
    recipient = _address(headers.get("reply-to", headers["from"]))
    if (
        not _RFC_ID.fullmatch(anchor)
        or received > now
        or recipient == account.casefold()
    ):
        raise ValueError
    matches = []
    uncertain = False
    for msg in messages:
        if msg is original:
            continue
        labels = msg.get("labelIds", [])
        if "DRAFT" in labels and "SENT" not in labels:
            continue
        h = _headers(msg, CHECK_HEADERS)
        if h.get("message-id") == anchor:
            raise ValueError
        if "SENT" not in labels:
            if _address(h["from"]) == account.casefold():
                uncertain = True
            continue
        if "DRAFT" in labels:
            raise ValueError
        if _time(msg) <= received:
            continue
        verdict = _check_reply(
            msg,
            h,
            account=account.casefold(),
            recipient=recipient,
            anchor=anchor,
            received=received,
            now=now,
        )
        if verdict == "match":
            matches.append(_time(msg))
        elif verdict == "unclear" or (
            not h.get("in-reply-to") and _address(h.get("to", "")) == recipient
        ):
            uncertain = True
    if matches:
        return _result("satisfied", "原会话中已找到对应的直接回复记录", min(matches))
    if uncertain:
        return _result("unknown", "发件身份、收件人或回复关系暂时无法核实")
    return _result("unsatisfied", "原会话中未查见对应的回复记录")


def match_thread(
    data: dict,
    account: str,
    thread_id: str,
    message_id: str,
    *,
    now: datetime,
) -> dict:
    try:
        return _match(data, account, thread_id, message_id, now)
    except _METADATA_ERRORS:
        return _result("unknown", "原信、会话或邮件头信息不完整，暂时无法核实")
