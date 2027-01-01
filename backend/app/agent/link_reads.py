"""Surface the HTTP tool for pasted links and normalize plain curl reads."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable

from app.models.types import Message, MessageRole, ToolCall, ToolDefinition
from app.tools.builtin import HttpRequestTool, ShellCommandTool
from app.tools.desktop_access import full_control
from app.tools.http_access import request_url
from app.tools.registry import ToolRegistry

_LINK = re.compile(r"""https?://[^\s<>"'，。！？、；（）【】]+""", re.I)
_CURL = re.compile(
    r"""(?i:curl(?:\.exe)?)[ \t]+"""
    r"""(?P<flags>(?:-(?:[ILsS]+|-head|-location|-silent|-show-error)[ \t]+)*)"""
    r"""(?P<quote>["']?)(?P<url>https?://[^\s"'<>|^$!;(){}\x60\\]+)(?P=quote)"""
)


def pasted_links(messages: Iterable[Message], registry: ToolRegistry) -> set[str]:
    if (
        "http_request" not in registry.names()
        or type(registry.get("http_request")) is not HttpRequestTool
    ):
        return set()
    return {
        url.rstrip(").,]")
        for message in messages
        if message.role is MessageRole.USER
        for url in _LINK.findall(message.content or "")
    }


def _curl_read(call: ToolCall, links: set[str]) -> ToolCall:
    if call.name != "run_shell_command":
        return call
    args = call.arguments
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return call
    if not isinstance(args, dict) or set(args) - {"command", "timeout_seconds"}:
        return call
    command = args.get("command")
    if not isinstance(command, str):
        return call
    match = _CURL.fullmatch(command.strip(" \t"))
    if not match or match["url"] not in links:
        return call
    url = match["url"]
    if "&" in url and not match["quote"]:
        return call
    try:
        request_url(url)
    except ValueError:
        return call
    flags = match["flags"]
    arguments = {"url": url}
    if "timeout_seconds" in args:
        timeout = args["timeout_seconds"]
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            return call
        arguments["timeout_seconds"] = timeout
    if "I" in flags or "--head" in flags:
        arguments["method"] = "HEAD"
    if "L" not in flags and "--location" not in flags:
        arguments["follow_redirects"] = False
    return ToolCall(id=call.id, name="http_request", arguments=arguments)


def asks_for_image_text(content: str) -> bool:
    return bool(
        re.search(r"\bocr\b|图片文字|图中文字|图上[的]*字|文字识别", content, re.I)
        or (
            re.search(r"图片|图中|配图|图上|截图|图文|image", content, re.I)
            and re.search(r"提取文字|识别文字|转写|读图|文字|transcribe", content, re.I)
        )
    )


def route_link_reads(
    message: Message,
    links: set[str],
    tools: Iterable[ToolDefinition],
    registry: ToolRegistry,
) -> Message:
    """Both built-ins must be present in this exact model request."""
    if not links or not message.tool_calls or full_control():
        return message
    if not {"http_request", "run_shell_command"} <= {tool.name for tool in tools}:
        return message
    if (
        not {"http_request", "run_shell_command"} <= set(registry.names())
        or type(registry.get("run_shell_command")) is not ShellCommandTool
        or type(registry.get("http_request")) is not HttpRequestTool
    ):
        return message
    calls = tuple(_curl_read(call, links) for call in message.tool_calls)
    if calls == message.tool_calls:
        return message
    return message.model_copy(update={"tool_calls": calls})
