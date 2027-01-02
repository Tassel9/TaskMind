"""Local maintenance commands with a temporary account database and no listener."""

import getpass
import sys
import warnings
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import uvicorn

from app.server.governed import __main__ as admin
from app.server.governed import app
from app.server.governed.identity import AuthenticationError, IdentityStore

_SECRET = "example-only account passphrase"


@pytest.fixture
def command(monkeypatch):
    # Simulate a POSIX process locally without ever changing the test runner's mask.
    monkeypatch.setattr(admin, "os", SimpleNamespace(name="posix", umask=Mock()))
    monkeypatch.setattr(uvicorn, "run", Mock())
    monkeypatch.setattr(app, "create_server", Mock())
    monkeypatch.setattr(getpass, "getpass", Mock(return_value=_SECRET))

    def invoke(root, *args):
        argv = ["taskmind", "--data-dir", str(root), *args]
        monkeypatch.setattr(sys, "argv", argv)
        return admin.main()

    return invoke


def test_commands_use_independent_data_directories(tmp_path, command, capsys):
    left = tmp_path / "left" / "data"
    right = tmp_path / "right"
    assert command(left, "init", "owner") == 0
    admin.os.umask.assert_called_with(0o077)
    assert command(left, "init", "duplicate") == 2
    assert command(left, "add-user", "member") == 0
    assert command(right, "init", "member") == 0

    first = IdentityStore(left / "accounts.sqlite3")
    second = IdentityStore(right / "accounts.sqlite3")
    token, member = first.login("member", _SECRET)
    other_token, owner = second.login("member", _SECRET)
    assert not member.is_admin and owner.is_admin
    assert member.workspace_id != owner.workspace_id
    with pytest.raises(AuthenticationError):
        second.authenticate(token)

    getpass.getpass.reset_mock()
    assert command(left, "disable-user", "member") == 0
    getpass.getpass.assert_not_called()
    with pytest.raises(AuthenticationError):
        first.authenticate(token)
    assert second.authenticate(other_token) == owner
    output = capsys.readouterr()
    assert all(s not in output.out + output.err for s in (_SECRET, token, other_token))
    app.create_server.assert_not_called()
    uvicorn.run.assert_not_called()


def test_uninitialized_directory_rejects_commands(tmp_path, command):
    root = tmp_path / "not-initialized"
    assert command(root, "add-user", "member") == 2
    assert command(root, "disable-user", "member") == 2
    assert command(root, "serve") == 2
    assert not root.exists()
    getpass.getpass.assert_not_called()
    uvicorn.run.assert_not_called()


def test_mismatch_allows_retry_without_bootstrapping(tmp_path, command, capsys):
    getpass.getpass.side_effect = [_SECRET, "different confirmation", _SECRET, _SECRET]
    assert command(tmp_path, "init", "owner") == 2
    assert command(tmp_path, "serve") == 2
    uvicorn.run.assert_not_called()
    assert command(tmp_path, "init", "owner") == 0
    output = capsys.readouterr()
    assert _SECRET not in output.out + output.err
    assert "different confirmation" not in output.out + output.err


def test_never_prompts_with_echo(tmp_path, command, capsys):
    def no_terminal(_prompt):
        warnings.warn("input would be echoed", getpass.GetPassWarning, stacklevel=2)
        pytest.fail("password input continued without an interactive terminal")

    getpass.getpass.side_effect = no_terminal
    assert command(tmp_path, "init", "owner") == 2
    assert getpass.getpass.call_count == 1
    assert "input would be echoed" not in capsys.readouterr().err


def test_serve_binds_locally_or_with_tls(tmp_path, command):
    assert command(tmp_path, "init", "owner") == 0
    assert command(tmp_path, "serve") == 0
    app.create_server.assert_called_once_with(tmp_path.resolve(), provider=None)
    uvicorn.run.assert_called_once_with(
        app.create_server.return_value,
        host="127.0.0.1",
        port=8765,
        workers=1,
        ssl_certfile=None,
        ssl_keyfile=None,
        proxy_headers=False,
        access_log=False,
        ws_max_size=64 * 1024,
        ws_max_queue=16,
        ws_per_message_deflate=False,
    )
    cert, key = tmp_path / "certificate.pem", tmp_path / "key.pem"
    cert.touch()
    key.touch()
    assert (
        command(
            tmp_path,
            "serve",
            "--host",
            "0.0.0.0",
            "--port",
            "8443",
            "--provider",
            "qwen",
            "--cert",
            str(cert),
            "--key",
            str(key),
        )
        == 0
    )
    app.create_server.assert_called_with(tmp_path.resolve(), provider="qwen")
    kwargs = uvicorn.run.call_args.kwargs
    assert kwargs["host"] == "0.0.0.0" and kwargs["port"] == 8443
    assert kwargs["ssl_certfile"] == str(cert) and kwargs["ssl_keyfile"] == str(key)


def test_serve_rejects_unsafe_or_invalid_bind_before_startup(tmp_path, command):
    assert command(tmp_path, "init", "owner") == 0
    missing = str(tmp_path / "missing.pem")
    for options in (
        ["--host", "0.0.0.0"],
        ["--host", "::"],
        ["--host", "server.example"],
        ["--cert", missing],
        ["--key", missing],
        ["--cert", missing, "--key", missing],
        ["--port", "0"],
        ["--port", "65536"],
    ):
        assert command(tmp_path, "serve", *options) == 2
    app.create_server.assert_not_called()
    uvicorn.run.assert_not_called()
