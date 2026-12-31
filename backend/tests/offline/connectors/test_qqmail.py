"""Exercise the QQ connector with synthetic IMAP responses and an in-memory vault."""

import imaplib
from datetime import UTC, datetime, timedelta

import pytest

from app.connectors import qqmail
from app.connectors.gmail_oauth import GmailError
from app.connectors.qqmail_auth import Login
from app.connectors.service import ConnectorService

ME = "owner@qq.com"
INVITER = "inviter@example.org"
ANCHOR = "<invite@example.org>"
LOGIN = Login(ME, "syntheticcodetest")
SENT = '"Sent Messages"'


class Vault:
    def __init__(self):
        self.data = {"pending": LOGIN}

    def read(self, cid):
        return self.data.get(cid)

    def write(self, cid, login):
        self.data[cid] = login

    def delete(self, cid):
        self.data.pop(cid, None)


class Mailbox:
    """Sequence numbers intentionally differ from UIDs in both folders."""

    def __init__(self):
        self.vault = Vault()
        self.folders = []
        self.fetches = []
        self.validity = b"901"
        self.inbox_size = 14
        self.sent_uids = [93]
        self.original = {"From": INVITER, "To": ME, "Message-ID": ANCHOR}
        self.reply = {
            "From": ME,
            "To": INVITER,
            "In-Reply-To": ANCHOR,
        }
        self.opened = self.closed = 0

    def open(self, login):
        assert login == LOGIN
        self.opened += 1
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.logout()

    def logout(self):
        self.closed += 1
        return "BYE", [b"logout"]

    def select(self, folder, readonly=False):
        assert readonly and folder in {"INBOX", SENT}
        self.folders.append(folder)
        count = self.inbox_size if folder == "INBOX" else len(self.sent_uids)
        return "OK", [str(count).encode()]

    def response(self, name):
        assert name == "UIDVALIDITY"
        return name, [self.validity]

    def fetch(self, sequence, query):
        assert self.folders[-1] == "INBOX" and sequence == "5:14"
        assert "SUBJECT" in query.upper()
        return self._headers(query)

    def uid(self, command, *args):
        sent = self.folders[-1] == SENT
        if command.upper() == "SEARCH":
            assert sent
            recipient = self.original.get("Reply-To", INVITER)
            assert args == (None, "TO", f'"{recipient}"', "SINCE", "31-Dec-2025")
            return "OK", [" ".join(map(str, self.sent_uids)).encode()]
        assert command.upper() == "FETCH"
        uid, query = args
        assert "SUBJECT" not in query.upper()
        if sent:
            assert sorted(map(int, uid.split(","))) == self.sent_uids[-20:]
            parts = []
            for requested in self.sent_uids[-20:]:
                parts.extend(self._headers(query, requested)[1])
            return "OK", parts
        assert uid == "71"
        return self._headers(query)

    def _headers(self, query, uid=71):
        self.fetches.append(self.folders[-1])
        assert query.upper().startswith("(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (")
        assert query.endswith(")])")
        fields = query.rsplit("(", 1)[1][:-3]
        requested = fields.upper().split()
        sent = self.folders[-1] == SENT
        seq, minute = (self.sent_uids.index(uid) + 1, "01") if sent else (14, "00")
        headers = {
            "Date": f"Thu, 01 Jan 2026 00:{minute}:00 +0000",
            "Subject": "PRIVATE-SUBJECT",
            "Message-ID": f"<reply-{uid}@qq.com>",
            **(self.reply if sent else self.original),
        }
        payload = (
            "".join(
                f"{key}: {value}\r\n"
                for key, value in headers.items()
                if key.upper() in requested and value is not None
            ).encode()
            + b"\r\n"
        )
        # The server may return UID after the literal in the trailing bytes.
        attrs, tail = ("", f" UID {uid})") if sent else (f"UID {uid} ", ")")
        meta = (
            f'{seq} ({attrs}INTERNALDATE "01-Jan-2026 00:{minute}:00 +0000" '
            f"BODY[HEADER.FIELDS ({fields})] {{{len(payload)}}}"
        ).encode()
        return "OK", [(meta, payload), tail.encode()]


@pytest.fixture
def mailbox(monkeypatch):
    box = Mailbox()
    monkeypatch.setattr(qqmail, "open_mailbox", box.open)
    box.provider = qqmail.QQMailProvider(vault=box.vault)
    yield box
    assert box.opened == box.closed


async def allowed():
    pass


async def pick(box):
    assert await box.provider.authorize("conn") == ME
    assert box.folders == ["INBOX"] and not box.fetches
    assert box.vault.data == {"conn": LOGIN}
    (choice,) = await box.provider.recent("conn", ME, allowed)
    assert choice["title"] == "PRIVATE-SUBJECT" and choice["sender"] == INVITER
    assert LOGIN.code not in repr(choice)
    return choice["thread_id"], choice["message_id"]


async def test_claim_pending_once_and_disconnect_only_this_account(mailbox):
    await pick(mailbox)
    with pytest.raises(GmailError):
        await mailbox.provider.authorize("second")
    another = Login("other@qq.com", "anotherdummycode")
    mailbox.vault.write("pending", another)
    await mailbox.provider.disconnect("conn")
    assert mailbox.vault.data == {"pending": another}
    with pytest.raises(GmailError):
        await mailbox.provider.recent("conn", ME, allowed)
    assert mailbox.opened == 2


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, "satisfied"),
        ({"To": "another@example.org"}, "unsatisfied"),
        ({"From": "alias@qq.com"}, "unknown"),
        ({"Auto-Submitted": "auto-replied"}, "unsatisfied"),
        ({"In-Reply-To": "<unrelated@example.org>"}, "unsatisfied"),
        ({"In-Reply-To": None}, "unknown"),
    ],
)
async def test_only_direct_personal_reply_counts(mailbox, change, expected):
    target = await pick(mailbox)
    mailbox.reply.update(change)
    result = await mailbox.provider.observe("conn", ME, *target, allowed)
    assert result["status"] == expected
    assert bool(result.get("source_at")) == (expected == "satisfied")
    assert mailbox.fetches == ["INBOX", "INBOX", SENT]
    for private in (ME, INVITER, ANCHOR, "PRIVATE-SUBJECT", LOGIN.code):
        assert private not in repr(result)


async def test_no_sent_matches(mailbox):
    target = await pick(mailbox)
    mailbox.sent_uids = []
    result = await mailbox.provider.observe("conn", ME, *target, allowed)
    assert result["status"] == "unsatisfied"
    assert mailbox.fetches == ["INBOX", "INBOX"]


async def test_reply_to_and_same_uid_in_two_folders(mailbox):
    mailbox.original["Reply-To"] = mailbox.reply["To"] = "alternate@example.org"
    mailbox.sent_uids = [71]
    target = await pick(mailbox)
    result = await mailbox.provider.observe("conn", ME, *target, allowed)
    assert result["status"] == "satisfied"


async def test_capped_search_cannot_prove_absence(mailbox):
    target = await pick(mailbox)
    mailbox.sent_uids = list(range(80, 101))
    mailbox.reply["In-Reply-To"] = "<unrelated@example.org>"
    with pytest.raises(GmailError, match="20"):
        await mailbox.provider.observe("conn", ME, *target, allowed)
    assert mailbox.fetches.count(SENT) == 20


async def test_empty_inbox_and_private_server_errors(mailbox, monkeypatch):
    mailbox.inbox_size = 0
    await mailbox.provider.authorize("conn")
    assert await mailbox.provider.recent("conn", ME, allowed) == []
    assert not mailbox.fetches

    def failed(*args, **kwargs):
        raise imaplib.IMAP4.error(f"{ME} {LOGIN.code}")

    monkeypatch.setattr(mailbox, "select", failed)
    with pytest.raises(GmailError) as exc:
        await mailbox.provider.recent("conn", ME, allowed)
    assert not exc.value.reauth
    assert ME not in str(exc.value) and LOGIN.code not in str(exc.value)


async def test_guard_and_account_prevent_new_reads(mailbox):
    target = await pick(mailbox)

    async def revoked():
        raise PermissionError("revoked")

    with pytest.raises(PermissionError):
        await mailbox.provider.observe("conn", ME, *target, revoked)
    with pytest.raises(GmailError):
        await mailbox.provider.recent("conn", "another@qq.com", allowed)
    assert mailbox.opened == 2


async def test_grant_rejects_reused_uid_after_uidvalidity_changes(mailbox, tmp_path):
    api = ConnectorService(tmp_path / "db.sqlite", tmp_path, qqmail=mailbox.provider)
    await api.initialize()
    try:
        cid = await api.start("qqmail")
        (choice,) = await api.recent("window", cid)
        gid = await api.create_grant(
            "window",
            cid,
            selection_id=choice["selection_id"],
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            background=True,
        )
        mailbox.validity = b"902"
        result = await api.observe(gid, background=True)
        assert result["status"] == "unknown"
        assert mailbox.fetches == ["INBOX"] and SENT not in mailbox.folders
        persisted = api.store.database.read_bytes()
        for private in (INVITER, ANCHOR, "PRIVATE-SUBJECT", LOGIN.code):
            assert private.encode() not in persisted
        await api.disconnect(cid)
        assert not mailbox.vault.data
    finally:
        api.close()
