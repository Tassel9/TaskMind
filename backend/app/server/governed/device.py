"""Opt-in private device operations. Only its operator can choose a local file."""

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

import httpx

from app.artifact import file_version

from . import device_local as local
from .client import _origin
from .devices import MAX_BYTES, MAX_SAVE, MAX_TTL
from .paths import regular_file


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


def _download(http: httpx.Client, artifact_id: str) -> bytes:
    if not re.fullmatch("[a-f0-9]{32}", artifact_id):
        raise ValueError("invalid artifact")
    with http.stream("GET", f"/artifacts/{artifact_id}/content") as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("incomplete artifact")
        data = bytearray()
        for chunk in response.iter_bytes(64 * 1024):
            if len(data) + len(chunk) > MAX_SAVE:
                raise ValueError("oversized artifact")
            data.extend(chunk)
        return bytes(data)


def _consent(args, path: Path, scope: str) -> dict | None:
    """A resume file only verifies the path supplied here by the operator."""
    command = getattr(args, "command", "allow")
    identity = [str(args.url), args.username, getattr(args, "account", None), scope]
    print(f"目标服务器 {args.url}  |  账号 {args.username}")
    print(f"本机文件 {path}")
    if command == "resume":
        state = local.restore(args.state)
        if (
            state["identity"] != identity
            or state["expires_at"] <= time()
            or state["operation"] not in ("read", "save")
        ):
            raise ValueError("pairing scope changed")
        if state["operation"] == "read":
            if input("继续授权读取原文件的指定版本？输入 YES 确认 ") != "YES":
                return None
            state["ask"] = True
        return state
    mode = "until" if getattr(args, "until", False) else "once"
    print(
        f"授权时限 {args.ttl} 秒，"
        + ("有效期内逐项使用。" if mode == "until" else "单次使用。")
    )
    save = command == "save"
    if save:
        local.new_target(path)
        if input("允许接收一个保存请求？写入前会再次确认。输入 YES 允许 ") != "YES":
            return None
        version, digest = secrets.token_hex(32), None
    else:
        if input("同意本机读取并核对文件版本？输入 YES 确认 ") != "YES":
            return None
        version, digest, _ = _snapshot(path)
        if (
            not args.ask
            and input(
                "同意在上述授权范围内将该版本全文上传至此账号并交给模型？输入 YES 确认 "
            )
            != "YES"
        ):
            return None
    return dict(
        identity=identity,
        version=version,
        digest=digest,
        mode=mode,
        operation="save" if save else "read",
        key=secrets.token_urlsafe(32),
        expires_at=int(time()) + args.ttl,
        ask=not save and args.ask,
    )


def _read_reply(path, state, allow):
    if not allow:
        return {"deny": "declined"}
    try:
        actual, _, text = _snapshot(path)
    except (ValueError, OSError, RuntimeError):
        return {"deny": "unavailable"}
    if actual != state["version"]:
        return {"deny": "changed"}
    if (
        state["ask"]
        and input("同意上传该版本全文并交给任务模型？输入 YES 允许 ") != "YES"
    ):
        return {"deny": "declined"}
    return {"text": text}


def _serve(
    args: argparse.Namespace, call: Callable[[str, dict], dict], download=None
) -> int:
    path = args.file.expanduser().absolute()
    scope = local.target_scope(path)
    state = _consent(args, path, scope)
    if not state:
        return 1
    key = state["key"]
    expires_at = state["expires_at"]
    stop = monotonic() + min(MAX_TTL, expires_at - time())
    save = state["operation"] == "save"
    directory = getattr(args, "state", None)

    def remaining(deadline: int) -> float:
        return min(deadline - time(), stop - monotonic())

    def retry(method: str, params: dict, deadline: int, *, saved_version=None):
        while remaining(deadline) > 0:
            if saved_version is not None:
                # A previous acknowledgement may have failed before reaching
                # the server. Recheck local bytes on every attempt.
                _delivery_version(path, scope, params["sha256"], prior=saved_version)
                if remaining(deadline) <= 0:
                    raise TimeoutError
            try:
                if method == "download":
                    return download(params["artifact_id"])
                return call(method, params)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500:
                    raise
            except httpx.TransportError:
                pass
            sleep(min(2, max(0, remaining(deadline))))
        raise TimeoutError

    if "grant_id" not in state:
        grant = retry(
            "pair",
            {
                "device_name": args.name,
                "label": args.label,
                "version": state["version"],
                "sha256": state["digest"],
                "mode": state["mode"],
                "operation": state["operation"],
                "expires_at": expires_at,
                "key_digest": hashlib.sha256(key.encode()).hexdigest(),
            },
            expires_at,
        )["grant"]
        state["grant_id"] = grant["grant_id"]
        if directory:
            try:
                local.persist(directory, state)
            except Exception:
                call("revoke", {"grant_id": state["grant_id"]})
                raise
    grant_id = state["grant_id"]
    if not re.fullmatch("[a-f0-9]{32}", grant_id):
        raise ValueError("invalid grant")
    message = "Ctrl+C 暂停，可在到期前恢复。" if directory else "Ctrl+C 撤销。"
    print(f"授权编号 {grant_id}，等待任务。{message}", flush=True)
    device = {"grant_id": grant_id, "key": key}
    try:
        while remaining(expires_at) > 0:
            result = retry("poll", device, expires_at)
            if result["state"] not in ("available", "waiting"):
                print("授权已结束，请查询历史回执。")
                return 0 if result["state"] == "delivered" else 1
            request = result["request"]
            if not request:
                sleep(min(2, max(0, remaining(expires_at))))
                continue
            fields = {"version", "job_id", "deadline", "request_id"}
            if save:
                fields.update({"artifact_id", "sha256"})
            if (
                set(request) != fields
                or request["version"] != state["version"]
                or not re.fullmatch(r"[a-f0-9]{32}", request["request_id"])
            ):
                raise ValueError("invalid request")
            deadline = min(expires_at, request["deadline"])
            request_id = request["request_id"]
            # Stable across device restarts so a lost claim can be resumed.
            claim_id = hashlib.sha256(f"{key}:{request_id}".encode()).hexdigest()[:32]
            claim = dict(device, request_id=request_id, claim_id=claim_id)
            reply = dict(claim, version=state["version"])

            def check_claim():
                confirmation = retry("claim", claim, deadline)
                if remaining(min(deadline, confirmation["deadline"])) <= 0:
                    raise TimeoutError

            saved_version = None
            if save:
                digest = request["sha256"]
                artifact = request["artifact_id"]
                if not re.fullmatch("[0-9a-f]{64}", digest) or not re.fullmatch(
                    "[0-9a-f]{32}", artifact
                ):
                    raise ValueError("invalid delivery")
                reply.update(artifact_id=artifact, sha256=digest)
                check_claim()
                deny, saved_version = _save(
                    path, directory, scope, request, retry, check_claim, deadline
                )
                if deny:
                    reply.update(deny=deny)
            else:
                allow = (
                    not state["ask"]
                    or input("任务请求读取指定文件，输入 YES 允许 ") == "YES"
                )
                check_claim()
                digest = state["digest"]
                reply.update(_read_reply(path, state, allow))
                if state["ask"] and "text" in reply:
                    check_claim()
            record = retry(
                "saved" if save else "reply",
                reply,
                deadline,
                saved_version=saved_version,
            )["grant"]
            if record["state"] == "denied":
                print("文件不可用、已变化或已拒绝。")
                return 1
            receipt = record["receipt"]
            if (
                record["state"] != "delivered"
                or receipt["sha256"] != digest
                or receipt["version"] != state["version"]
                or receipt["request_id"] != request_id
            ):
                raise ValueError("invalid receipt")
            print(f"文件已交付，内容摘要 {digest}。", flush=True)
            if state["mode"] == "once":
                return 0
        raise TimeoutError
    except KeyboardInterrupt:
        if not directory:
            call("revoke", {"grant_id": grant_id})
            print("授权已撤销。")
        raise


def _delivery_version(
    path: Path,
    scope: str,
    digest: str,
    *,
    created: os.stat_result | None = None,
    prior: str | None = None,
) -> str:
    """Hash the exact delivered file. Metadata alone cannot confirm its bytes."""
    regular_file(path)
    first = path.lstat()
    version = file_version(first, digest)
    if (
        local.target_scope(path) != scope
        or first.st_size > MAX_SAVE
        or (created is not None and not os.path.samestat(first, created))
        or (prior is not None and version != prior)
    ):
        raise ValueError("delivery changed")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if file_version(opened, digest) != version or opened.st_nlink != 1:
            raise ValueError("delivery changed")
        data = stream.read(MAX_SAVE + 1)
        last = os.fstat(stream.fileno())
    regular_file(path)
    if (
        len(data) != first.st_size
        or hashlib.sha256(data).hexdigest() != digest
        or local.target_scope(path) != scope
        or file_version(last, digest) != version
        or file_version(path.lstat(), digest) != version
    ):
        raise ValueError("delivery changed")
    return version


def _save(path, directory, scope, request, retry, check_claim, deadline):
    artifact, digest = request["artifact_id"], request["sha256"]
    if directory and (directory / "receipt").exists():
        # Local write already committed. Only retry its acknowledgement.
        receipt = local.restore(directory, receipt=True)
        if receipt["request"] != request or not isinstance(receipt["version"], str):
            raise ValueError("check prior delivery")
        return None, receipt["version"]
    try:
        local.new_target(path)
    except (ValueError, OSError):
        return "unavailable", None
    print(f"产物编号 {artifact}  |  SHA-256 {digest}")
    if input(f"将此产物保存为新文件 {path}？输入 YES 确认 ") != "YES":
        return "declined", None
    check_claim()
    data = retry("download", request, deadline)
    if len(data) > MAX_SAVE or hashlib.sha256(data).hexdigest() != digest:
        return "unavailable", None
    check_claim()
    try:
        opened = local.write_once(path, scope, data)
        version = _delivery_version(path, scope, digest, created=opened)
    except (ValueError, OSError):
        return "unavailable", None
    if directory:
        local.persist(
            directory,
            {"request": request, "version": version},
            receipt=True,
        )
    return None, version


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
            if args.command in ("allow", "save", "resume"):
                user = response.json()["user"]
                args.account = [user["user_id"], user["workspace_id"]]
                return _serve(
                    args,
                    lambda name, params: _rpc(http, name, params),
                    lambda artifact: _download(http, artifact),
                )
            params = {"grant_id": args.grant_id} if args.command != "list" else {}
            method = args.command
            if method == "deliver":
                method = "save"
                params["artifact_id"] = args.artifact_id
            print(json.dumps(_rpc(http, method, params), ensure_ascii=False))
            return 0
        finally:
            with suppress(httpx.HTTPError):
                http.post("/auth/logout")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="授权指定设备读取或保存一份 UTF-8 文本"
    )
    parser.add_argument("--url", type=_origin, default="http://127.0.0.1:8765")
    parser.add_argument("--username", required=True)
    parser.add_argument("--ca-file", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("allow", "save", "resume"):
        sub = commands.add_parser(name)
        sub.add_argument("--file", required=True, type=Path)
        sub.add_argument(
            "--state",
            required=name == "resume",
            type=Path,
            help="专用新目录，供离线续接",
        )
        if name != "resume":
            sub.add_argument("--name", required=True, help="设备别名")
            sub.add_argument("--label", required=True, help="文件别名")
            sub.add_argument("--ttl", type=int, default=900)
        if name == "allow":
            sub.add_argument(
                "--ask", action="store_true", help="每次读取及上传时分别确认"
            )
            sub.add_argument(
                "--until", action="store_true", help="到期前允许逐项使用同一版本"
            )
    commands.add_parser("list")
    commands.add_parser("revoke").add_argument("grant_id")
    commands.add_parser("history").add_argument("grant_id")
    delivery = commands.add_parser("deliver", help="请求设备保存本账号的产物")
    delivery.add_argument("grant_id")
    delivery.add_argument("artifact_id")
    args = parser.parse_args(argv)
    if args.command in ("allow", "save") and not 1 <= args.ttl <= MAX_TTL:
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
