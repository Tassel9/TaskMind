"""Opt-in device reader. Only its operator can choose a local file."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import secrets
import ssl
import stat
import sys
import warnings
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from time import monotonic, sleep, time
from uuid import uuid4

import httpx

from app.artifact import file_version

from .client import _origin
from .devices import MAX_BYTES, MAX_TTL


def _snapshot(path: Path) -> tuple[str, str, str]:
    """Pin file identity and UTF-8 bytes together, including on Windows."""
    if os.name == "nt" and (path.drive.startswith("\\") or ":" in path.name):
        raise ValueError("local files only")
    if path.resolve(strict=True) != path:
        raise ValueError("file must not be redirected")
    first = path.lstat()
    if (
        not stat.S_ISREG(first.st_mode)
        or first.st_nlink != 1
        or not 0 < first.st_size <= MAX_BYTES
    ):
        raise ValueError("expected one small regular file")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(first, opened):
            raise ValueError("file changed")
        raw = stream.read(MAX_BYTES + 1)
        last = os.fstat(stream.fileno())
    digest = hashlib.sha256(raw).hexdigest()
    version = file_version(first, digest)
    if (
        len(raw) != first.st_size
        or not raw.strip()
        or b"\0" in raw
        or path.resolve(strict=True) != path
        or any(
            file_version(item, digest) != version
            for item in (opened, last, path.lstat())
        )
    ):
        raise ValueError("unstable or invalid text")
    return version, digest, raw.decode("utf8")


def _rpc(http: httpx.Client, method: str, params: dict) -> dict:
    request = {
        "jsonrpc": "2.0",
        "method": f"device.{method}",
        "id": 1,
        "params": params,
    }
    response = http.post("/rpc", json=request)
    response.raise_for_status()
    body = response.json()
    if (
        not isinstance(body, dict)
        or body.get("id") != 1
        or body.get("jsonrpc") != "2.0"
        or "error" in body
        or not isinstance(body.get("result"), dict)
    ):
        raise ValueError("unconfirmed device request")
    return body["result"]


def _serve(args: argparse.Namespace, call: Callable[[str, dict], dict]) -> int:
    path = args.file.expanduser().absolute()
    print(f"目标服务器 {args.url}  |  账号 {args.username}")
    print(f"本机授权文件 {path}  |  单次授权 {args.ttl} 秒")
    if (
        input("同意核验此文件，并向该账号的一个任务提供此版本全文？输入 YES 确认 ")
        != "YES"
    ):
        return 1
    version, digest, _ = _snapshot(path)
    key = secrets.token_urlsafe(32)
    expires_at = int(time()) + args.ttl
    stop = monotonic() + args.ttl

    def remaining(deadline: int) -> float:
        return min(deadline - time(), stop - monotonic())

    def retry(method: str, params: dict, deadline: int) -> dict:
        # A lost response retries the same claim or cached bytes, never the read.
        while remaining(deadline) > 0:
            try:
                return call(method, params)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500:
                    raise
            except httpx.TransportError:
                pass
            sleep(min(2, max(0, remaining(deadline))))
        raise TimeoutError

    grant = retry(
        "pair",
        {
            "device_name": args.name,
            "label": args.label,
            "version": version,
            "sha256": digest,
            "expires_at": expires_at,
            "key_digest": hashlib.sha256(key.encode()).hexdigest(),
        },
        expires_at,
    )["grant"]
    grant_id = grant["grant_id"]
    if not re.fullmatch("[a-f0-9]{32}", grant_id):
        raise ValueError("invalid grant")
    print(f"授权编号 {grant_id}，等待任务。按 Ctrl+C 撤销。", flush=True)
    device = {"grant_id": grant_id, "key": key}
    try:
        while remaining(expires_at) > 0:
            result = retry("poll", device, expires_at)
            if result["state"] not in ("available", "waiting"):
                print("授权已结束。")
                return 1
            request = result["request"]
            if not request:
                sleep(2)
                continue
            if (
                set(request) != {"version", "job_id", "deadline", "request_id"}
                or request["version"] != version
            ):
                raise ValueError("wrong version")
            deadline = min(expires_at, request["deadline"])
            allow = (
                not args.ask or input("任务请求读取指定文件，输入 YES 允许 ") == "YES"
            )
            claim = dict(device, request_id=request["request_id"], claim_id=uuid4().hex)
            # Recheck cancellation after an offline wait or a local prompt.
            confirmation = retry("claim", claim, deadline)
            deadline = min(deadline, confirmation["deadline"])
            if remaining(deadline) <= 0:
                raise TimeoutError
            reply = dict(claim, version=version)
            if not allow:
                reply["deny"] = "declined"
            else:
                try:
                    actual, _, text = _snapshot(path)
                    if actual == version:
                        reply["text"] = text
                    else:
                        reply["deny"] = "changed"
                except (ValueError, OSError, RuntimeError):
                    reply["deny"] = "unavailable"
            record = retry("reply", reply, deadline)["grant"]
            if record["state"] == "denied":
                print("文件不可用、已变化或已拒绝。本次未发送正文。")
                return 1
            receipt = record["receipt"]
            if (
                record["state"] != "delivered"
                or receipt["sha256"] != digest
                or receipt["version"] != version
                or receipt["request_id"] != request["request_id"]
            ):
                raise ValueError("invalid receipt")
            print(f"文件已交付，内容摘要 {digest}。")
            return 0
        raise TimeoutError
    except KeyboardInterrupt:
        call("revoke", {"grant_id": grant_id})
        print("授权已撤销。")
        raise


def _run(args: argparse.Namespace) -> int:
    verify = ssl.create_default_context(cafile=args.ca_file) if args.ca_file else True
    with httpx.Client(
        base_url=args.url,
        verify=verify,
        timeout=10,
        trust_env=False,
        follow_redirects=False,
    ) as http:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("请输入登录密码 ")
        response = http.post(
            "/auth/login", json={"username": args.username, "password": password}
        )
        response.raise_for_status()
        token = response.json()["access_token"]
        if not re.fullmatch(r"[A-Za-z0-9._~-]+", token):
            raise ValueError("invalid session")
        http.headers["Authorization"] = f"Bearer {token}"
        try:
            if args.command == "allow":
                return _serve(args, lambda name, params: _rpc(http, name, params))
            params = {"grant_id": args.grant_id} if args.command == "revoke" else {}
            print(json.dumps(_rpc(http, args.command, params), ensure_ascii=False))
            return 0
        finally:
            with suppress(httpx.HTTPError):
                http.post("/auth/logout")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="授权单次读取一份 UTF-8 文本")
    parser.add_argument("--url", type=_origin, default="http://127.0.0.1:8765")
    parser.add_argument("--username", required=True)
    parser.add_argument("--ca-file", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    allow = commands.add_parser("allow")
    allow.add_argument("--file", required=True, type=Path)
    allow.add_argument("--name", required=True, help="设备别名")
    allow.add_argument("--label", required=True, help="文件别名")
    allow.add_argument("--ttl", type=int, default=900)
    allow.add_argument("--ask", action="store_true", help="读取时再次确认")
    commands.add_parser("list")
    commands.add_parser("revoke").add_argument("grant_id")
    args = parser.parse_args(argv)
    if args.command == "allow" and not 1 <= args.ttl <= MAX_TTL:
        parser.error(f"授权时间须为 1 至 {MAX_TTL} 秒")
    try:
        return _run(args)
    except KeyboardInterrupt:
        return 130
    except (
        EOFError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
        getpass.GetPassWarning,
        httpx.HTTPError,
    ):
        print("操作未确认，请核对本机文件、网络、授权状态及回执。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
