"""Fixed HTTPS feed, with synthetic DNS, response data and credentials."""

import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest

from app.models.types import ToolCall
from app.paths import CREDENTIAL_NAMESPACE
from app.run_scope import RunScope, current_run_scope
from app.sandbox import SandboxPolicyError, feed, snapshots
from app.tools import (
    ApprovalGate,
    ApprovalResponse,
    ApprovalScope,
    InMemoryPermissionRuleStore,
    PermissionEffect,
    ToolExecutor,
    ToolRegistry,
    build_safe_rule,
)
from app.tools.builtin.sandbox_feed import SandboxFeedTool
from app.tools.hooks import ToolExecutionContext

URL = "https://samples.example.org/v1/items"
TOKEN = "synthetic-feed-credential"
BODY = b'{"rows":[1,2,3]}'


class Decisions(ApprovalGate):
    def __init__(self):
        self.requests = []

    async def request_approval(self, request):
        self.requests.append(request)
        return ApprovalResponse(
            decision="approved" if len(self.requests) == 1 else "denied",
            scope="conversation",
        )


@pytest.fixture
async def service(tmp_path, monkeypatch):
    scope = RunScope(None, run_id="run")
    reset = current_run_scope.set(scope)
    state = SimpleNamespace(
        scope=scope,
        addresses=["93.184.216.34"],
        sent=[],
        reads=[],
        status=200,
        data=BODY,
        headers={"Content-Type": "application/json"},
        tool=SandboxFeedTool(tmp_path, feed.Feed(URL, "bearer")),
    )

    async def dns(host, port, **kwargs):
        assert host == "samples.example.org" and port == 443
        return [(None, None, None, None, (ip, port)) for ip in state.addresses]

    def credential(url):
        state.reads.append(url)
        return TOKEN

    async def reply(request):
        state.sent.append(request)
        return httpx.Response(
            state.status, headers=state.headers, stream=httpx.ByteStream(state.data)
        )

    client = httpx.AsyncClient

    def open_client(**kwargs):
        assert kwargs["trust_env"] is False and not kwargs["follow_redirects"]
        assert kwargs["verify"].check_hostname
        return client(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    monkeypatch.setattr(feed, "_credential", credential)
    monkeypatch.setattr(httpx, "AsyncClient", open_client)
    try:
        yield state
    finally:
        current_run_scope.reset(reset)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "https://bad@example.org",
        URL + "?id=2",
        URL + "#fragment",
        URL + "/../x",
        URL + "/%2f",
        URL + "\n",
        "https://example.org:443",
        "https://127.0.0.1",
        "https://localhost",
    ],
)
def test_reject_config(url):
    with pytest.raises(ValueError):
        feed.Feed(url, "bearer")


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_registry_requires_valid_opt_in(tmp_path, monkeypatch):
    from app.tools.builtin import build_builtin_tool_registry

    def enabled():
        return "fetch_sandbox_input" in build_builtin_tool_registry(tmp_path).names()

    monkeypatch.delenv("TASKMIND_SANDBOX_FEED_URL", raising=False)
    assert not enabled()
    monkeypatch.setenv("TASKMIND_SANDBOX_FEED_URL", URL)
    monkeypatch.setenv("TASKMIND_SANDBOX_FEED_AUTH", "bearer")
    assert enabled()
    monkeypatch.setenv("TASKMIND_SANDBOX_FEED_AUTH", "bad")
    assert not enabled()


async def test_one_approval_one_get_manifest_only(tmp_path, service):
    gate = Decisions()
    rules = InMemoryPermissionRuleStore()
    name = service.tool.definition.name
    registry = ToolRegistry()
    registry.register(service.tool)
    runner = ToolExecutor(registry, rule_store=rules, approval_gate=gate)
    # A remembered rule must not expand to this service.
    await rules.add(
        build_safe_rule(
            tool_name=name,
            arguments={},
            scope=ApprovalScope.CONVERSATION,
            scope_id="chat",
        )
    )

    async def call(chat):
        request = ToolCall(id="feed", name=name, arguments={})
        return await runner.execute(
            request,
            context=ToolExecutionContext(
                tool_call=request,
                run_id="run",
                conversation_id=chat,
            ),
        )

    first = await call("chat")
    assert first.success, first.error
    assert not (await call("chat")).success
    assert not (await call("other")).success
    assert len(gate.requests) == 3 and len(await rules.list()) == 1
    assert URL in gate.requests[0].description
    assert service.reads == [URL]
    (sent,) = service.sent
    assert str(sent.url) == "https://93.184.216.34/v1/items"
    assert (
        sent.headers["Host"] == sent.extensions["sni_hostname"] == "samples.example.org"
    )
    assert sent.method == "GET" and not sent.content
    assert sent.headers["authorization"] == "Bearer " + TOKEN
    assert "cookie" not in sent.headers
    for value in (first, gate.requests, runner.execution_records, service.scope):
        assert TOKEN not in repr(value) and "rows" not in repr(value)
    key = json.loads(first.output)["snapshot"]["id"]
    assert snapshots.load(tmp_path, key) == (("service.json", BODY),)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "ip", ["127.0.0.1", "10.2.2.1", "100.64.0.1", "::1", "::ffff:127.0.0.1", "ff02::1"]
)
async def test_mixed_dns_never_reads_or_sends(service, ip):
    service.addresses.append(ip)
    with pytest.raises(SandboxPolicyError):
        await service.tool.execute({})
    assert not service.sent and not service.reads


@pytest.mark.parametrize(
    "status,headers,body",
    [
        (307, {"location": URL}, BODY),
        (401, {}, TOKEN.encode()),
        (200, {"content-encoding": "gzip"}, BODY),
        (200, {"content-type": "text/html"}, BODY),
        pytest.param(200, {}, b"[" + b" " * (1 << 20) + b"]", id="oversize"),
        (200, {}, b'{"value":"synthetic-feed-credential"}'),
        (200, {}, rb'{"value":"synthetic\u002dfeed-credential"}'),
        (200, {}, b'{"access_token":"different"}'),
        (200, {}, b'{"a":1,"a":2}'),
        (200, {}, b'{"no_end"'),
    ],
)
async def test_reject_response_without_preview_or_snapshot(
    service, status, headers, body
):
    service.status = status
    service.headers.update(headers)
    service.data = body
    with pytest.raises(SandboxPolicyError) as failure:
        await service.tool.execute({})
    assert TOKEN not in str(failure.value)
    assert len(service.sent) == 1 and not service.scope.sandbox_files


async def test_no_arguments_and_anon_without_credential(service, tmp_path):
    for args in ({"url": URL}, {"method": "POST"}, {"headers": {}}, {"body": ""}):
        with pytest.raises(ValueError):
            await service.tool.execute(args)
    assert not service.sent and not service.reads
    await SandboxFeedTool(tmp_path, feed.Feed(URL, "none")).execute({})
    assert "authorization" not in service.sent[0].headers and not service.reads


async def test_deny_during_approval_prevents_request(service):
    store = InMemoryPermissionRuleStore()
    registry = ToolRegistry()
    registry.register(service.tool)
    name = service.tool.definition.name

    class Revoke(ApprovalGate):
        async def request_approval(self, request):
            await store.add(
                build_safe_rule(
                    tool_name=name,
                    arguments={},
                    scope=ApprovalScope.CONVERSATION,
                    scope_id="chat",
                    effect=PermissionEffect.DENY,
                )
            )
            return ApprovalResponse(decision="approved")

    runner = ToolExecutor(registry, rule_store=store, approval_gate=Revoke())
    call = ToolCall(id="test", name=name, arguments={})
    result = await runner.execute(
        call,
        context=ToolExecutionContext(
            tool_call=call, run_id="run", conversation_id="chat"
        ),
    )
    assert not result.success and "permission changed" in result.error
    assert not service.sent and not service.reads


@pytest.mark.skipif(os.name != "nt", reason="Windows credential API")
def test_bearer_key_is_bound_to_exact_configured_url(monkeypatch):
    import hashlib

    import win32cred

    calls = []

    def read(target, kind):
        calls.append((target, kind))
        return {"CredentialBlob": TOKEN.encode("utf-16-le")}

    monkeypatch.setattr(win32cred, "CredRead", read)
    for url in (URL, URL + "/next"):
        assert feed._credential(url) == TOKEN
        key = hashlib.sha256(url.encode("ascii")).hexdigest()
        assert calls[-1] == (
            f"{CREDENTIAL_NAMESPACE}.sandbox-feed/" + key,
            win32cred.CRED_TYPE_GENERIC,
        )
    assert calls[0] != calls[1]


async def test_revocation_before_send(service, monkeypatch):
    def missing(url):
        raise ValueError(TOKEN)

    monkeypatch.setattr(feed, "_credential", missing)
    with pytest.raises(SandboxPolicyError) as failure:
        await service.tool.execute({})
    assert TOKEN not in str(failure.value)
    assert not service.sent

    def cancel(url):
        service.scope.stopped = True
        return TOKEN

    monkeypatch.setattr(feed, "_credential", cancel)
    with pytest.raises(asyncio.CancelledError):
        await service.tool.execute({})
    assert not service.sent and not service.scope.sandbox_files
