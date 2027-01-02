"""Synthetic HTTP and WebSocket transports for the authenticated CLI."""

import json
from contextlib import contextmanager

import httpx
import pytest

from app.server.governed import client

_ACCOUNT = ["--username", "example"]
_ARTIFACT = "a" * 32


@pytest.fixture
def server(monkeypatch):
    requests = []
    replies = {"/auth/login": httpx.Response(200, json={"access_token": "sample"})}

    def respond(request):
        requests.append(request.url.path)
        if request.url.path == "/auth/login":
            assert "Authorization" not in request.headers
            assert json.loads(request.content) == {
                "username": "example", "password": "synthetic",
            }
        else:
            assert request.headers["authorization"] == "Bearer sample"
        return replies.get(request.url.path, httpx.Response(204))

    factory = httpx.Client

    def transport(**kwargs):
        assert not kwargs["follow_redirects"] and not kwargs["trust_env"]
        return factory(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "Client", transport)
    monkeypatch.setattr(client.getpass, "getpass", lambda _: "synthetic")
    return requests, replies


@pytest.mark.parametrize(
    ("command", "arguments", "expected"),
    [
        ("agent.list", [], {}),
        ("writer.memory.get", [], {}),
        ("writer.memory.set", ["0"], {"revision": 0, "text": "短句"}),
        ("writer.memory.set", ["1", "--clear"], {"revision": 1, "text": ""}),
        ("agent.run", ["abc"], {"task_id": "abc"}),
        ("artifact.list", ["demo"], {"conversation_id": "demo"}),
        ("artifact.get", ["abc"], {"id": "abc"}),
        ("approval.approve", ["abc"], {"approval_id": "abc"}),
        ("approval.deny", ["abc"], {"approval_id": "abc"}),
        ("task.plan_accept", ["abc"], {"task_id": "abc"}),
        (
            "task.create", ["demo", "周报", "--description", "草稿"],
            {"conversation_id": "demo", "title": "周报", "description": "草稿"},
        ),
    ],
)
def test_notification_before_result(
    server, monkeypatch, capsys, command, arguments, expected,
):
    requests, _ = server
    monkeypatch.setattr("builtins.input", lambda _: "短句")
    messages = iter([
        {"jsonrpc": "2.0", "method": "task.created", "params": {"private": "event"}},
        {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}},
    ])

    class Socket:
        def send(self, message):
            assert json.loads(message) == {
                "jsonrpc": "2.0", "id": 1, "method": command, "params": expected,
            }

        def recv(self, timeout):
            assert timeout > (120 if command == "agent.run" else 0)
            return json.dumps(next(messages))

    @contextmanager
    def connect(url, **kwargs):
        assert url == "ws://127.0.0.1:8765/rpc"
        assert kwargs["additional_headers"] == {"Authorization": "Bearer sample"}
        assert kwargs.get("proxy") is kwargs["ssl"] is None
        yield Socket()

    monkeypatch.setattr(client, "connect", connect)
    assert client.main([*_ACCOUNT, command, *arguments]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert requests == ["/auth/login", "/auth/logout"]


def test_tls_ca_and_logout_on_failure(server, monkeypatch, capsys):
    requests, _ = server
    context = client.ssl.create_default_context()

    def tls(*, cafile):
        assert cafile.name == "test.pem"
        return context

    def fail(url, **kwargs):
        assert url == "wss://server.example/rpc"
        assert kwargs["ssl"] is context
        raise OSError("synthetic sample")

    monkeypatch.setattr(client.ssl, "create_default_context", tls)
    monkeypatch.setattr(client, "connect", fail)
    assert client.main([
        *_ACCOUNT, "--url", "https://server.example", "--ca-file", "test.pem",
        "task.list", "demo",
    ]) == 1
    assert requests == ["/auth/login", "/auth/logout"]
    output = capsys.readouterr()
    assert "sample" not in output.err + output.out
    assert "synthetic" not in output.err + output.out


@pytest.mark.parametrize("url", [
    "http://remote.example", "http://localhost.example",
    "https://name:secret@server.example", "https://server.example/path",
    "https://server.example?token=secret", "ws://localhost", "http://127.0.0.1:70000",
])
def test_reject_unsafe_origin_before_login(server, capsys, url):
    requests, _ = server
    with pytest.raises(SystemExit):
        client.main([*_ACCOUNT, "--url", url, "watch"])
    assert not requests
    assert "secret" not in capsys.readouterr().err


def test_download_exclusive_and_no_redirect(server, tmp_path):
    requests, replies = server
    endpoint = f"/artifacts/{_ARTIFACT}/content"
    target = tmp_path / "report"
    args = [*_ACCOUNT, "download", _ARTIFACT, str(target)]
    replies[endpoint] = httpx.Response(307, headers={"location": "/other"})
    assert client.main(args) == 1
    assert not target.exists()
    assert requests == ["/auth/login", endpoint, "/auth/logout"]
    replies[endpoint] = httpx.Response(200, content=b"first")
    assert client.main(args) == 0
    replies[endpoint] = httpx.Response(200, content=b"second")
    assert client.main(args) == 1
    assert target.read_bytes() == b"first"
    assert requests[-1] == "/auth/logout"


def test_interrupted_download_cleans_partial_file(server, tmp_path):
    requests, replies = server

    def interrupted():
        yield b"partial"
        raise httpx.ReadTimeout("interrupted")

    replies[f"/artifacts/{_ARTIFACT}/content"] = httpx.Response(
        200, content=interrupted(),
    )
    target = tmp_path / "report"
    assert client.main([*_ACCOUNT, "download", _ARTIFACT, str(target)]) == 1
    assert not target.exists()
    assert requests[-1] == "/auth/logout"


def test_login_redirect_is_rejected(server):
    requests, replies = server
    replies["/auth/login"] = httpx.Response(307, headers={"location": "/other"})
    assert client.main([*_ACCOUNT, "watch"]) == 1
    assert requests == ["/auth/login"]


def test_rpc_error_never_reflects_error_message(server, monkeypatch, capsys):
    requests, _ = server

    class Socket:
        def send(self, message):
            assert json.loads(message)["method"] == "task.get"

        def recv(self, timeout):
            return json.dumps({
                "jsonrpc": "2.0", "id": 1,
                "error": {"code": -32004, "message": "synthetic sample"},
            })

    @contextmanager
    def connect(*args, **kwargs):
        yield Socket()

    monkeypatch.setattr(client, "connect", connect)
    assert client.main([*_ACCOUNT, "task.get", "abc"]) == 1
    result = capsys.readouterr()
    assert not result.out and "-32004" in result.err
    assert "sample" not in result.err and "synthetic" not in result.err
    assert requests[-1] == "/auth/logout"


def test_watch_interrupt_logs_out(server, monkeypatch, capsys):
    requests, _ = server

    @contextmanager
    def connect(*args, **kwargs):
        def stream():
            yield json.dumps({"method": "task.created"})
            raise KeyboardInterrupt

        yield stream()

    monkeypatch.setattr(client, "connect", connect)
    assert client.main([*_ACCOUNT, "watch"]) == 130
    assert json.loads(capsys.readouterr().out) == {"method": "task.created"}
    assert requests[-1] == "/auth/logout"

def test_blank_preference_does_not_clear_or_login(server, monkeypatch):
    requests, _ = server
    monkeypatch.setattr("builtins.input", lambda _: " ")
    assert client.main([*_ACCOUNT, "writer.memory.set", "1"]) == 1
    assert not requests
