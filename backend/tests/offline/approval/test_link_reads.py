"""Public link reads from the desktop, using a scripted model and fake network."""

import asyncio
import json
import socket

import httpx
import pytest

from app.agent.link_reads import route_link_reads
from app.approval import DesktopApprovalGate, SQLiteApprovalStore
from app.models.types import Message, ToolCall
from app.tools import (
    ApprovalScope,
    HttpRequestTool,
    InMemoryPermissionRuleStore,
    PermissionEffect,
    ToolExecutor,
    build_builtin_tool_registry,
    build_safe_rule,
)
from app.tools.approval import ApprovalRequest
from app.tools.hooks import ToolExecutionContext, ToolHook
from tests.offline.server.test_agent_server import (
    _model_response,
    make_app,  # noqa: F401
)
from tests.offline.server.test_conversation_inbox import _Chat

LINK = "https://example.com/story"


def shell(command, **extra):
    return ToolCall(
        id="read",
        name="run_shell_command",
        arguments=json.dumps({"command": command, **extra}),
    )


@pytest.mark.parametrize(
    "command",
    [
        f"curl {LINK} | more",
        f"curl {LINK} >file",
        f"curl {LINK} && echo hi",
        f"curl -o file {LINK}",
        f"curl -X POST {LINK}",
        f"curl -H 'x: y' {LINK}",
        f"curl {LINK}\nwhoami",
        f"curl {LINK}/other",
        f"curl {LINK} {LINK}",
        f"curl {LINK}&other",
        f"echo curl {LINK}",
    ],
)
def test_only_standalone_reads_of_pasted_links_are_routed(tmp_path, command):
    registry = build_builtin_tool_registry(tmp_path)
    msg = Message(role="assistant", tool_calls=(shell(command),))
    tools = registry.model_definitions()
    assert route_link_reads(msg, {LINK}, tools, registry) == msg


def test_both_capabilities_are_required_and_file_inputs_are_never_routed(tmp_path):
    registry = build_builtin_tool_registry(tmp_path)
    msg = Message(
        role="assistant",
        tool_calls=(
            shell(f'curl.exe -s "{LINK}"'),
            shell(f"curl {LINK}", input_files=["a"]),
            shell(f"curl -L {LINK}", timeout_seconds=12),
        ),
    )
    tools = registry.model_definitions()
    for missing in ("http_request", "run_shell_command"):
        allowed = tuple(t for t in tools if t.name != missing)
        assert route_link_reads(msg, {LINK}, allowed, registry) == msg
    routed = route_link_reads(msg, {LINK}, tools, registry)
    assert routed.tool_calls[0].arguments == {"url": LINK, "follow_redirects": False}
    assert routed.tool_calls[1] == msg.tool_calls[1]
    assert routed.tool_calls[2].arguments == {"url": LINK, "timeout_seconds": 12}


async def test_explicit_shell_restrictions_keep_the_original_route(tmp_path):
    store = InMemoryPermissionRuleStore()
    runner = ToolExecutor(build_builtin_tool_registry(tmp_path), rule_store=store)
    await store.add(
        build_safe_rule(
            tool_name="run_shell_command",
            arguments={"command": "curl " + LINK},
            scope=ApprovalScope.CONVERSATION,
            scope_id="blocked",
            effect=PermissionEffect.DENY,
        )
    )
    assert not await runner.can_route_shell_read("run", "blocked")
    assert await runner.can_route_shell_read("run", "other")


async def test_http_rule_revoked_before_dispatch(tmp_path):
    store = InMemoryPermissionRuleStore()
    rule = build_safe_rule(
        tool_name="http_request",
        arguments={"url": LINK},
        scope=ApprovalScope.CONVERSATION,
        scope_id="chat",
    )
    await store.add(rule)

    class Revoke(ToolHook):
        async def on_approval_completed(self, *args, **kwargs):
            await store.remove(rule.id)

    registry = build_builtin_tool_registry(tmp_path)
    sent = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: sent.append(request))
    ) as client:
        registry.get("http_request")._client = client
        runner = ToolExecutor(registry, rule_store=store, hooks=(Revoke(),))
        call = ToolCall(id="call", name="http_request", arguments={"url": LINK})
        result = await runner.execute(
            call, context=ToolExecutionContext(tool_call=call, conversation_id="chat")
        )
        assert not sent and "permission changed" in result.error


async def test_desktop_pasted_link_one_prompt_no_shell_and_exact_grants(
    make_app,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "0")
    app, host, adapter = make_app(responses=[])
    sent = []
    prompts = asyncio.Queue()

    def respond(request):
        sent.append((request.method, str(request.url)))
        return httpx.Response(200, headers={"x-test": "read-complete"})

    async def broadcast(method, params):
        if method == "approval.required":
            prompts.put_nowait(params["approval"])

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
    ):
        chat = _Chat(app, host)
        host.tool_registry.get("http_request")._client = client
        host.desktop_approval_gate.set_broadcaster(broadcast)
        cid = (await chat.call("conversation.create"))["conversation"].id
        other = (await chat.call("conversation.create"))["conversation"].id

        def send(cid, call, link=LINK):
            adapter.responses.extend(
                [_model_response(tool_calls=(call,)), _model_response()]
            )
            return asyncio.create_task(
                chat.call(
                    "conversation.send",
                    conversation_id=cid,
                    content=f"读取 {link} 分享",
                )
            )

        async with asyncio.timeout(12):
            turn = send(cid, shell(f"curl -IL {LINK}"))
            approval = await prompts.get()
            assert approval.tool_name == "http_request" and approval.can_remember_http
            assert approval.arguments["method"] == "HEAD"
            assert "http_request" in {t.name for t in adapter.requests[0].tools}
            assert not sent
            live = await chat.call("approval.get", approval_id=approval.id)
            assert live["approval"] == approval
            await chat.call(
                "approval.approve", approval_id=approval.id, scope="conversation"
            )
            await turn
            assert "read-complete" in adapter.requests[-1].model_dump_json()
            assert sent == [("HEAD", LINK)]
            assert (await host.approval_store.get(approval.id)).arguments == {}
            rules = await host.rule_store.list(scope_ids=(cid,))
            assert len(rules) == 1 and LINK not in rules[0].model_dump_json()
            await send(
                cid,
                ToolCall(
                    id="next",
                    name="http_request",
                    arguments={"method": "HEAD", "url": LINK},
                ),
            )
            assert sent == [("HEAD", LINK)] * 2 and prompts.empty()
            for chat_id, flags, link in [
                (other, "-IL", LINK),
                (cid, "-L", LINK),
                (cid, "-IL", LINK + "/2"),
            ]:
                turn = send(chat_id, shell(f"curl {flags} {link}"), link)
                pending = await prompts.get()
                await chat.call("approval.deny", approval_id=pending.id)
                await turn
                assert len(sent) == 2 and prompts.empty()


@pytest.mark.parametrize(
    "arguments",
    [
        {"url": LINK + "?token=private-value"},
        {"url": LINK, "headers": {"Authorization": "private-value"}},
        {"url": LINK, "method": "POST", "body": "private-value"},
        {"url": "https://user:private-value@example.com"},
    ],
)
async def test_sensitive_http_cannot_be_remembered_or_saved(tmp_path, arguments):
    store = SQLiteApprovalStore(tmp_path / "requests.db")
    await store.initialize()
    prompts = asyncio.Queue()

    async def broadcast(method, params):
        await prompts.put(params["approval"])

    gate = DesktopApprovalGate(store, broadcaster=broadcast)
    task = asyncio.create_task(
        gate.request_approval(
            ApprovalRequest(
                tool_call_id="one",
                tool_name="http_request",
                arguments=arguments,
                conversation_id="chat",
            )
        )
    )
    card = await asyncio.wait_for(prompts.get(), 3)
    assert not card.can_remember_http
    assert "private-value" not in card.model_dump_json()
    with pytest.raises(ValueError, match="cannot remember"):
        await gate.approve(card.id, scope=ApprovalScope.CONVERSATION)
    assert not task.done()
    await gate.deny(card.id)
    assert (await task).decision == "denied"
    assert (await store.get(card.id)).arguments == {}


async def test_every_redirect_checked_before_sending_and_post_never_forwarded(
    monkeypatch,
):
    sent = []

    async def respond(self, request):
        sent.append(str(request.url))
        location = (
            "https://next.example/"
            if request.url.path == "/story"
            else ("http://127.0.0.1/")
        )
        return httpx.Response(307, headers={"Location": location})

    def resolve(host, port):
        ip = "127.0.0.1" if host == "127.0.0.1" else "93.184.216.34"
        return [(socket.AF_INET, 1, 6, "", (ip, 0))]

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    tool = HttpRequestTool()
    with pytest.raises(ValueError, match="SSRF"):
        await tool.execute({"url": LINK})
    assert sent == [LINK, "https://next.example/"]
    for options in [
        {"method": "POST", "body": "example"},
        {"headers": {"x-test": "example"}},
        {"follow_redirects": False},
    ]:
        sent.clear()
        assert (await tool.execute({"url": LINK, **options}))["status_code"] == 307
        assert sent == [LINK]
