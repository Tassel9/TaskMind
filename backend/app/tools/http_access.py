"""Shared request parsing for the HTTP approval preview and dispatch."""

from __future__ import annotations

from typing import Any

import httpx


def request_url(value: Any) -> httpx.URL:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("Expected a public HTTP(S) URL")
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError("Invalid HTTP(S) URL") from None
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo:
        raise ValueError("Expected an HTTP(S) URL without embedded credentials")
    return url


def anonymous_read(args: dict[str, Any]) -> bool:
    return (
        args.get("method", "GET") in ("GET", "HEAD")
        and not args.get("headers")
        and args.get("body") is None
    )


def remember_http(args: dict[str, Any]) -> bool:
    if not anonymous_read(args) or not args.keys() <= {
        "url",
        "method",
        "timeout_seconds",
        "headers",
        "body",
        "follow_redirects",
    }:
        return False
    try:
        url = request_url(args.get("url"))
    except ValueError:
        return False
    # Queries often carry signed links.
    return not url.query and not url.fragment


def http_preview(args: dict[str, Any]) -> dict[str, Any]:
    """Only a live, redacted preview is shared with approval clients."""
    try:
        url = request_url(args.get("url"))
    except ValueError:
        return {"url": "", "method": "INVALID"}
    preview = {
        "method": args.get("method", "GET"),
        "url": str(url.copy_with(query=None, fragment=None))
        + ("?…" if url.query else ""),
        "follow_redirects": anonymous_read(args) and args.get("follow_redirects", True),
    }
    if args.get("headers") and isinstance(args["headers"], dict):
        preview["headers"] = {key: "••••" for key in args["headers"]}
    if isinstance(args.get("body"), str):
        preview["body"] = "••••"
        preview["body_bytes"] = len(args["body"].encode("utf-8", errors="replace"))
    if isinstance(args.get("timeout_seconds"), (int, float)):
        preview["timeout_seconds"] = args["timeout_seconds"]
    if args.get("extract_images") is True:
        preview["extract_images"] = True
    return preview
