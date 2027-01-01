"""Synthetic public galleries only. No provider keys or network traffic."""

import asyncio
import base64
import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from app.models.config import ProviderConfig
from app.models.providers.anthropic import AnthropicAdapter
from app.models.providers.openai_compatible import OpenAICompatibleAdapter
from app.models.selection import ModelSelection, select_model
from app.models.types import ApiStyle, ModelUsage, ToolCall
from app.tools.builtin.http_request import HttpRequestTool
from app.tools.builtin.web_images import ArticleImages, WebImageReader
from tests.offline.server.test_agent_server import (
    _model_response,
    make_app,  # noqa: F401
)
from tests.offline.server.test_conversation_inbox import _Chat

LINK = "https://example.com/post"
JPEG = b"\xff\xd8\xff"


@pytest.fixture
def gallery(monkeypatch):
    calls = []

    def resolve(host, port):
        ip = "127.0.0.1" if host == "127.0.0.1" else "93.184.216.34"
        return [(socket.AF_INET, 1, 6, "", (ip, 0))]

    async def send(self, request):
        assert "cookie" not in request.headers
        calls.append(request.url.path)
        if request.url.path == "/post":
            return httpx.Response(
                302, headers={"location": "/note", "set-cookie": "test=1"}
            )
        if request.url.path == "/note":
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text=(
                    '<img src="/avatar"><meta property="og:image" content="/logo">'
                    + "".join(
                        f'<img data-xhs-img src="//cdn.example/{i}?token=private">'
                        for i in [1, 1, 2, 3, 4, 5, 6]
                    )
                ),
            )
        if request.url.path == "/2":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})
        if request.url.path == "/login":
            return httpx.Response(200, text="<img src='/logo'>")
        return httpx.Response(200, content=JPEG + request.url.path.encode())

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return calls


async def test_gallery_single_approval_and_ordered_vision(
    make_app,  # noqa: F811
    tmp_path,
    monkeypatch,
    gallery,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "0")
    call = ToolCall(
        id="ocr",
        name="http_request",
        arguments={
            "url": LINK,
            "extract_images": True,
        },
    )
    app, host, adapter = make_app(
        responses=[_model_response(tool_calls=(call,)), _model_response()]
    )
    batches = []

    async def transcribe(model, prompt, images):
        batches.append([base64.b64decode(data)[3:] for mime, data in images])
        return "图文转写", ModelUsage(total_tokens=3)

    adapter.read_images = transcribe
    prompts = asyncio.Queue()

    async def broadcast(method, params):
        if method == "approval.required":
            prompts.put_nowait(params["approval"])

    async with app.router.lifespan_context(app), asyncio.timeout(12):
        chat = _Chat(app, host)
        host.desktop_approval_gate.set_broadcaster(broadcast)
        cid = (await chat.call("conversation.create"))["conversation"].id
        task = asyncio.create_task(
            chat.call(
                "conversation.send", conversation_id=cid, content="读取图片文字 " + LINK
            )
        )
        card = await prompts.get()
        assert "extract_images=true" in adapter.requests[0].model_dump_json()
        assert not gallery and not card.can_remember_http
        assert card.arguments["extract_images"] and card.reason == "fake / fake-model"
        await chat.call("approval.approve", approval_id=card.id)
        await task
        assert gallery == ["/post", "/note", "/1", "/2", "/3", "/4", "/5", "/6"]
        assert batches == [[b"/1", b"/3", b"/4", b"/5"], [b"/6"]]
        assert prompts.empty()
        content = adapter.requests[-1].messages[-1].content
        assert "private" not in content and "图文转写" in content
        output = json.loads(json.loads(content)["output"])
        assert output["failed_downloads"] == [2]
        assert output["images_sent_successfully"] == 5


def test_article_priority():
    parser = ArticleImages(LINK)
    parser.feed(
        '<img src="/nav"><main><img src="/icon" width="18">'
        '<img data-src="picture.png"><img src="file:///bad"></main>'
    )
    assert parser.links() == ["https://example.com/picture.png"]


async def test_no_credentials_login_or_local_fallback(gallery):
    tool = HttpRequestTool()
    fake = SimpleNamespace(read_images=AsyncMock(side_effect=ValueError("private")))
    registry = SimpleNamespace(get=lambda _: fake)
    tool.image_reader = WebImageReader(registry, "cloud", "vision")
    args = {"url": LINK, "extract_images": True}
    with select_model(ModelSelection(provider="local-qwen4", model="local")):
        with pytest.raises(ValueError, match="云端"):
            await tool.execute(args)
    for extra in ({"headers": {"Cookie": "a"}}, {"method": "POST"}, {"body": "x"}):
        with pytest.raises(ValueError):
            await tool.execute({**args, **extra})
    assert not gallery
    with pytest.raises(ValueError, match="登录"):
        await tool.execute({**args, "url": "https://example.com/login"})
    result = await tool.execute({**args, "url": "https://example.com/photo"})
    assert "视觉模型调用失败" in result["problem"] and "private" not in str(result)
    assert result["images_sent_successfully"] == 0
    assert gallery == ["/login", "/photo"]


@pytest.mark.parametrize("style", list(ApiStyle))
async def test_ephemeral_image_payload(style):
    anthropic = style == ApiStyle.ANTHROPIC_MESSAGES
    config = ProviderConfig(
        provider="anthropic" if anthropic else "openai",
        model="test",
        api_style=style,
        api_key=SecretStr("offline"),
    )
    part = SimpleNamespace(type="text", text="abc")
    create = AsyncMock(
        return_value=SimpleNamespace(
            id="id",
            model="test",
            stop_reason="end_turn",
            content=[part],
            output_text="abc",
            choices=[SimpleNamespace(message=SimpleNamespace(content="abc"))],
            usage=SimpleNamespace(
                input_tokens=5,
                prompt_tokens=5,
                output_tokens=3,
                completion_tokens=3,
                total_tokens=8,
            ),
        )
    )
    endpoint = SimpleNamespace(create=create)
    client = SimpleNamespace(
        messages=endpoint,
        responses=endpoint,
        chat=SimpleNamespace(completions=endpoint),
    )
    adapter = (AnthropicAdapter if anthropic else OpenAICompatibleAdapter)(
        config, client=client
    )
    text, usage = await adapter.read_images("vision", "read", [("image/jpeg", "abc")])
    assert text == "abc" and usage.total_tokens == 8
    payload = create.await_args.kwargs
    assert payload["model"] == "vision" and "tools" not in payload
    if anthropic:
        assert payload["messages"][0]["content"][1]["source"]["data"] == "abc"
    else:
        assert "data:image/jpeg;base64,abc" in json.dumps(payload)
