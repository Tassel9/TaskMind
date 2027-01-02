"""No live credentials or network calls in the QQ setup tests."""

import imaplib
import ssl
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.connectors import qqmail_auth as auth
from app.connectors.gmail_oauth import GmailError
from app.connectors.qqmail_auth import PENDING, Login, QQVault, configure
from app.paths import CREDENTIAL_NAMESPACE

LOGIN = Login("fixture@qq.com", "fixtureonlytoken")


@pytest.fixture
def imap(monkeypatch):
    class Missing(Exception):
        winerror = 1168

    rows = {}

    def write(item):
        assert item["Persist"] == 2
        assert item["TargetName"].startswith(f"{CREDENTIAL_NAMESPACE}.qqmail/")
        rows[item["TargetName"]] = {
            "UserName": item["UserName"],
            "CredentialBlob": item["CredentialBlob"].encode("utf-16-le"),
        }

    def read(target, kind):
        if target not in rows:
            raise Missing
        return rows[target]

    monkeypatch.setitem(
        sys.modules,
        "win32cred",
        SimpleNamespace(
            CRED_TYPE_GENERIC=1,
            CRED_PERSIST_LOCAL_MACHINE=2,
            CredWrite=write,
            CredRead=read,
            CredDelete=lambda target, kind: rows.pop(target),
        ),
    )
    monkeypatch.setattr(auth, "sys", SimpleNamespace(platform="win32"))
    factory = MagicMock()
    monkeypatch.setattr(imaplib, "IMAP4_SSL", factory)
    conn = factory.return_value
    conn.__enter__.return_value = conn
    conn.select.return_value = "OK", [b"0"]
    return factory, conn


def test_verify_tls_and_readonly_inbox_before_staging(imap):
    factory, conn = imap
    configure(LOGIN)
    assert factory.call_args.args == ("imap.qq.com", 993)
    context = factory.call_args.kwargs["ssl_context"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    conn.login.assert_called_once_with(LOGIN.account, LOGIN.code)
    conn.select.assert_called_once_with("INBOX", readonly=True)
    conn.fetch.assert_not_called()
    assert QQVault().read(PENDING) == LOGIN
    assert LOGIN.code not in repr(LOGIN) and LOGIN.account not in repr(LOGIN)
    with pytest.raises(GmailError):
        configure(Login("another@qq.com", "anotherfixturetoken"))
    assert QQVault().read(PENDING) == LOGIN
    assert factory.call_count == 1
    QQVault().delete(PENDING)
    assert QQVault().read(PENDING) is None


@pytest.mark.parametrize("failure", ["auth", "inbox", "transport"])
def test_failure_never_stores_or_echoes_private_data(imap, failure):
    factory, conn = imap
    if failure == "auth":
        conn.login.side_effect = imaplib.IMAP4.error(LOGIN.code)
    elif failure == "inbox":
        conn.select.return_value = "NO", [LOGIN.account]
    else:
        factory.side_effect = OSError(LOGIN.code)
    with pytest.raises(GmailError) as exc:
        configure(LOGIN)
    assert LOGIN.code not in str(exc.value) and LOGIN.account not in str(exc.value)
    assert QQVault().read(PENDING) is None


def test_reject_unsupported_addresses_and_control_characters():
    for address, code in [
        ("test@example.org", LOGIN.code),
        ("test\r\n@qq.com", LOGIN.code),
        (LOGIN.account, LOGIN.code + "\n"),
    ]:
        with pytest.raises(GmailError):
            Login(address, code)
