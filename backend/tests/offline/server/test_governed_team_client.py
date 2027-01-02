"""New CLI routes use mocked transports and disposable credential files."""

import json
import os
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest

from app.server.governed import client

_SPACE = "f" * 32
_USER = ["--username", "owner"]
_TEAM = [*_USER, "--workspace", _SPACE]
_TOKEN = "T" * 43
_SERVICE = "@scheduler.test"


@pytest.fixture
def server(monkeypatch):
    state = SimpleNamespace(requests=[], calls=[], reject=set())

    def respond(request):
        path = request.url.path
        state.requests.append(path)
        if path in {"/auth/login", "/auth/logout"}:
            assert "x-taskmind-workspace" not in request.headers
            if path == "/auth/login":
                assert "authorization" not in request.headers
                return httpx.Response(200, json={"access_token": "synthetic"})
            assert request.headers["authorization"] == "Bearer synthetic"
            return httpx.Response(204)
        assert path == "/rpc"
        body = json.loads(request.content)
        assert body["jsonrpc"] == "2.0" and body["id"] == 1
        method = body["method"]
        state.calls.append((method, body["params"], request.headers))
        result = {"jsonrpc": "2.0", "id": 1}
        if method in state.reject:
            result["error"] = {"code": -32001, "message": _TOKEN}
        elif method == "team.service_create":
            result["result"] = {
                "username": _SERVICE,
                "user_id": "a" * 32,
                "workspace_id": _SPACE,
                "expires_at": 1900000000,
                "token": _TOKEN,
                "internal": _TOKEN,
            }
        else:
            result["result"] = {"ok": True}
        return httpx.Response(200, json=result)

    factory = httpx.Client

    def make(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return factory(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "Client", make)
    monkeypatch.setattr(client.getpass, "getpass", lambda _: "synthetic passphrase")
    monkeypatch.setattr(
        client, "connect", lambda *a, **kw: pytest.fail("unexpected socket")
    )
    return state


@pytest.mark.parametrize(
    ("args", "params"),
    [
        (["team.list"], {}),
        (
            ["team.create", "lab", "--organization", "org", "--quota", "0"],
            {"name": "lab", "organization": "org", "quota": 0},
        ),
        (
            ["team.create", "lab", "--organization-id", _SPACE],
            {"name": "lab", "organization_id": _SPACE},
        ),
        (["team.members"], {}),
        (
            ["team.set_member", "someone", "admin"],
            {"username": "someone", "role": "admin"},
        ),
        (["team.remove", "someone"], {"username": "someone"}),
        (["team.transfer", "new"], {"username": "new"}),
        (
            ["team.transfer_job", "xyz", "member"],
            {"job_id": "xyz", "username": "member"},
        ),
        (["team.quota", "35"], {"quota": 35}),
        (["team.service_revoke", _SERVICE], {"username": _SERVICE}),
        (["team.audit", "--limit", "3", "--offset", "10"], {"limit": 3, "offset": 10}),
        (["job.events", "--limit", "25", "--after", "4"], {"limit": 25, "after": 4}),
        (["cluster.status"], {}),
        (["cluster.drain", "node-a"], {"worker_id": "node-a"}),
        (["cluster.resume", "node-a"], {"worker_id": "node-a"}),
        (["cluster.disable", "node-a"], {"worker_id": "node-a"}),
    ],
)
def test_governance_requests_and_logout(server, args, params, capsys):
    cluster = args[0].startswith("cluster.")
    assert client.main([*(_USER if cluster else _TEAM), *args]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert server.requests == ["/auth/login", "/rpc", "/auth/logout"]
    ((method, actual, headers),) = server.calls
    assert method == args[0] and actual == params
    assert headers["authorization"] == "Bearer synthetic"
    assert headers.get("x-taskmind-workspace") == (None if cluster else _SPACE)


def _create(target):
    return [
        *_TEAM,
        "team.service_create",
        "scheduler",
        "--ttl-seconds",
        "60",
        "--output",
        str(target),
    ]


def test_issue_to_private_file_and_use_without_password_or_logout(
    server, tmp_path, capsys
):
    path = tmp_path / "service.token"
    assert client.main(_create(path)) == 0
    recorded = capsys.readouterr()
    assert _TOKEN not in recorded.out + recorded.err
    assert json.loads(recorded.out)["username"] == _SERVICE
    assert path.read_text(encoding="ascii") == _TOKEN
    if os.name == "nt":
        import win32security as sec

        sd = sec.GetNamedSecurityInfo(
            str(path), sec.SE_FILE_OBJECT, sec.DACL_SECURITY_INFORMATION
        )
        assert sd.GetSecurityDescriptorDacl().GetAceCount() == 1
        assert sd.GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED
    else:
        assert path.stat().st_mode & 0o077 == 0
    assert server.calls[0][1] == {"name": "scheduler", "ttl_seconds": 60}
    server.requests.clear()
    assert client.main(["--service-token-file", str(path), "job.events"]) == 0
    assert server.requests == ["/rpc"]
    assert server.calls[-1][2]["authorization"] == "Bearer " + _TOKEN
    assert client.main(_create(path)) == 1
    assert server.requests == ["/rpc"]
    assert path.read_text(encoding="ascii") == _TOKEN


def test_credential_failure_revokes_only_new_identity_and_preserves_secrets(
    server, tmp_path, monkeypatch, capsys
):
    path = tmp_path / "service.token"

    def fail(_):
        raise OSError(_TOKEN)

    monkeypatch.setattr(client.os, "fsync", fail)
    assert client.main(_create(path)) == 1
    assert not path.exists()
    assert [method for method, _, _ in server.calls] == [
        "team.service_create",
        "team.service_revoke",
    ]
    _, params, headers = server.calls[-1]
    assert params == {"username": _SERVICE}
    assert headers["x-taskmind-workspace"] == _SPACE
    assert server.requests[-1] == "/auth/logout"
    recorded = capsys.readouterr()
    assert _TOKEN not in recorded.out + recorded.err
    server.reject.add("team.service_revoke")
    assert client.main(_create(path)) == 1
    assert not path.exists()
    recorded = capsys.readouterr()
    assert "无法确认" in recorded.err
    assert _TOKEN not in recorded.out + recorded.err


def test_already_existing_destination_even_on_race_never_creates_account(
    server, tmp_path, monkeypatch
):
    target = tmp_path / "existing"
    create = client._private_file

    def race(path):
        path.write_bytes(b"unrelated")
        return create(path)

    monkeypatch.setattr(client, "_private_file", race)
    assert client.main(_create(target)) == 1
    assert not server.calls
    assert target.read_bytes() == b"unrelated"


def test_server_denial_removes_reservation_but_does_not_revoke_others(
    server, tmp_path, capsys
):
    target = tmp_path / "unavailable"
    server.reject.add("team.service_create")
    assert client.main(_create(target)) == 1
    assert not target.exists()
    assert len(server.calls) == 1
    recorded = capsys.readouterr()
    assert "-32001" in recorded.err
    assert _TOKEN not in recorded.out + recorded.err


def test_unsafe_credential_and_invalid_team_selector_cannot_fall_back(server, tmp_path):
    path = tmp_path / "service.token"
    path.write_text("invalid", encoding="ascii")
    assert client.main(["--service-token-file", str(path), "job.events"]) == 1
    assert client.main([*_USER, "--workspace", "", "job.events"]) == 1
    assert client.main([*_USER, "--workspace", "wrong", "team.members"]) == 1
    assert client.main([*_USER, "team.transfer", "other"]) == 1
    assert not server.requests
    if os.name == "posix":
        path.write_text(_TOKEN, encoding="ascii")
        path.chmod(0o644)
        assert client.main(["--service-token-file", str(path), "job.events"]) == 1
        assert not server.requests


def test_service_websocket_preserves_workspace_and_avoids_logout(
    server, tmp_path, monkeypatch, capsys
):
    path = tmp_path / "service.token"
    assert client.main(_create(path)) == 0
    server.requests.clear()

    @contextmanager
    def socket(url, **kwargs):
        assert kwargs["additional_headers"] == {
            "Authorization": "Bearer " + _TOKEN,
            "X-TaskMind-Workspace": _SPACE,
        }
        yield [json.dumps({"method": "job.updated"})]

    monkeypatch.setattr(client, "connect", socket)
    assert (
        client.main(["--service-token-file", str(path), "--workspace", _SPACE, "watch"])
        == 0
    )
    assert not server.requests
    captured = capsys.readouterr()
    assert _TOKEN not in captured.out + captured.err


def test_cli_real_team_transfer_and_service_lifecycle(tmp_path, monkeypatch, capsys):
    from fastapi.testclient import TestClient

    from app.server.governed import identity
    from app.server.governed.identity import IdentityStore
    from tests.offline.server.test_governed_server import _PASSWORD, _app

    monkeypatch.setattr(identity, "_ROUNDS", 1)
    monkeypatch.setattr(client.getpass, "getpass", lambda _: _PASSWORD)
    root = tmp_path / "data"
    store = IdentityStore(root / "accounts.sqlite3")
    store.bootstrap("owner", _PASSWORD)
    store.create_user("successor", _PASSWORD)
    app, _ = _app(root)
    factory = httpx.Client
    with TestClient(app) as api:

        def route(request):
            result = api.request(
                request.method,
                request.url.path,
                content=request.content,
                headers=dict(request.headers),
            )
            return httpx.Response(result.status_code, content=result.content)

        def make(**options):
            return factory(transport=httpx.MockTransport(route), **options)

        monkeypatch.setattr(httpx, "Client", make)

        def run(*args):
            assert client.main(list(args)) == 0
            return json.loads(capsys.readouterr().out)

        team = run(*_USER, "team.create", "group")["team"]
        scope = ["--workspace", team["workspace_id"]]
        owner = [*_USER, *scope]
        successor = ["--username", "successor", *scope]
        run(*owner, "team.set_member", "successor", "viewer")
        path = tmp_path / "credential"
        service = run(*owner, "team.service_create", "agent", "--output", str(path))
        assert "token" not in service
        auth = ["--service-token-file", str(path)]
        assert run(*auth, "job.events")["events"] == []
        assert run(*owner, "team.transfer", "successor")["ok"]
        assert run(*_USER, "team.list")["teams"][0]["role"] == "admin"
        assert run(*successor, "team.quota", "12")["ok"]
        run(*successor, "team.service_revoke", service["username"])
        assert client.main([*auth, "job.events"]) == 1
        assert "401" in capsys.readouterr().err
