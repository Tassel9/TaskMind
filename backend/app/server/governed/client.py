"""One-command client for the independent, authenticated TaskMind server."""

import argparse
import getpass
import inspect
import json
import re
import ssl
import sys
import time
import warnings
from pathlib import Path
from uuid import uuid4

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

# websockets 15 added implicit proxy discovery. Keep credentials off proxies.
_DIRECT = {"proxy": None} if "proxy" in inspect.signature(connect).parameters else {}
_METHODS = {
    "job.submit": ("title",),
    "job.list": (),
    "job.get": ("job_id",),
    "job.audit": ("job_id",),
    "job.cancel": ("job_id",),
    "job.decide": ("job_id", "decision"),
    "device.list": (),
    "device.revoke": ("grant_id",),
    "writer.memory.get": (),
    "writer.memory.set": (),
    "agent.list": (),
    "agent.revisions": (),
    "agent.draft": ("prompt",),
    "agent.publish": ("version",),
    "agent.disable": ("version",),
    "agent.run": ("task_id",),
    "artifact.list": ("conversation_id",),
    "artifact.get": ("id",),
    "task.create": ("conversation_id", "title"),
    "task.list": ("conversation_id",),
    "task.get": ("task_id",),
    "task.plan_accept": ("task_id",),
    "task.plan_reject": ("task_id",),
    "approval.list": (),
    "approval.get": ("approval_id",),
    "approval.approve": ("approval_id",),
    "approval.deny": ("approval_id",),
}


def _origin(value: str) -> httpx.URL:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise argparse.ArgumentTypeError("无效的服务器地址") from None
    if (
        not url.host
        or url.userinfo
        or (url.port is not None and not 1 <= url.port <= 65535)
        or url.raw_path != b"/"
        or url.fragment
        or url.scheme not in {"http", "https"}
        or (url.scheme == "http" and url.host not in {"127.0.0.1", "::1", "localhost"})
    ):
        raise argparse.ArgumentTypeError("请输入服务器根地址，远程连接须使用 HTTPS")
    return url


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="连接 TaskMind 多用户服务器")
    parser.add_argument("--url", type=_origin, default="http://127.0.0.1:8765")
    parser.add_argument("--ca-file", type=Path, help="受信任的 CA 证书文件")
    parser.add_argument("--username", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    for method, names in _METHODS.items():
        command = commands.add_parser(method)
        for name in names:
            command.add_argument(name)
        if method == "writer.memory.set":
            command.add_argument("revision", type=int, help="当前写作偏好版本号")
            command.add_argument("--clear", action="store_true", help="清空写作偏好")
        if method in {"job.submit", "job.decide"}:
            command.add_argument("--request-key", default=None)
        if method == "job.submit":
            command.add_argument("--description", default="")
            command.add_argument("--run-at", type=int, help="Unix timestamp (seconds)")
            source = command.add_mutually_exclusive_group()
            source.add_argument("--file", type=Path)
            source.add_argument("--grant-id")
        if method == "task.create":
            command.add_argument("--description")
    commands.add_parser("watch", help="订阅当前工作区事件，Ctrl+C 结束")
    download = commands.add_parser("download", help="下载产物到新文件")
    download.add_argument("artifact_id")
    download.add_argument("output", type=Path)
    return parser


def _download(http: httpx.Client, artifact_id: str, output: Path) -> None:
    if not re.fullmatch("[0-9a-f]{32}", artifact_id):
        raise ValueError("Invalid artifact ID")
    with http.stream("GET", f"/artifacts/{artifact_id}/content") as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Incomplete artifact")
        with output.open("xb") as target:
            try:
                for chunk in response.iter_bytes():
                    target.write(chunk)
                target.flush()
            except BaseException:
                target.close()
                output.unlink(missing_ok=True)
                raise


def _rpc(args: argparse.Namespace, auth: str, tls: ssl.SSLContext | None) -> int:
    url = args.url.copy_with(scheme="wss" if tls else "ws", path="/rpc")
    # The synchronous transport performs a single handshake without redirects.
    with connect(
        str(url), ssl=tls, additional_headers={"Authorization": auth}, **_DIRECT
    ) as socket:
        if args.command == "watch":
            for frame in socket:
                print(json.dumps(json.loads(frame), ensure_ascii=False), flush=True)
            return 0
        params = {name: getattr(args, name) for name in _METHODS[args.command]}
        if args.command == "writer.memory.set":
            params.update(revision=args.revision, text=args.text)
        if args.command in {"job.submit", "job.decide"}:
            params["request_key"] = args.request_key or uuid4().hex
            print("请求编号", params["request_key"], file=sys.stderr)
        if args.command == "job.submit":
            params["description"] = args.description
            if args.run_at is not None:
                params["run_at"] = args.run_at
            if args.grant_id:
                params["grant_id"] = args.grant_id
            if args.file:
                if not args.file.is_file():
                    raise ValueError("Expected a regular file")
                with args.file.open("rb") as stream:
                    content = stream.read(8193)
                if len(content) > 8192:
                    raise ValueError("Input too large")
                params.update(filename=args.file.name, content=content.decode("utf8"))
        if args.command == "task.create" and args.description is not None:
            params["description"] = args.description
        request = {"jsonrpc": "2.0", "id": 1, "method": args.command, "params": params}
        socket.send(json.dumps(request))
        deadline = time.monotonic() + (150 if args.command == "agent.run" else 30)
        while True:
            frame = json.loads(socket.recv(timeout=deadline - time.monotonic()))
            if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                raise ValueError("Invalid RPC reply")
            if frame.get("id") != 1:
                continue  # Workspace notifications can arrive before our reply.
            if "error" in frame:
                error = frame["error"]
                code = error.get("code") if isinstance(error, dict) else None
                status = f"（RPC {code}）" if type(code) is int else ""
                print(f"操作未获准{status}，请检查参数和状态。", file=sys.stderr)
                return 1
            print(json.dumps(frame["result"], ensure_ascii=False))
            return 0


def _run(args: argparse.Namespace) -> int:
    if args.command == "writer.memory.set":
        # Keep private content out of the shell history and process arguments.
        args.text = "" if args.clear else input("输入一行写作偏好，最多 1000 字 ")
        if not args.clear and not args.text.strip():
            print("内容为空。如需清空，请指定 --clear。", file=sys.stderr)
            return 1
    tls = None
    if args.url.scheme == "https":
        tls = ssl.create_default_context(cafile=args.ca_file)
    with httpx.Client(
        base_url=args.url, verify=tls or True, follow_redirects=False, trust_env=False
    ) as http:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("请输入登录密码 ")
        login = http.post(
            "/auth/login", json={"username": args.username, "password": password}
        )
        login.raise_for_status()
        token = login.json()["access_token"]
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~-]+", token):
            raise ValueError("Invalid login response")
        auth = f"Bearer {token}"
        http.headers["Authorization"] = auth
        try:
            if args.command == "download":
                _download(http, args.artifact_id, args.output)
                return 0
            return _rpc(args, auth, tls)
        finally:
            try:
                http.post("/auth/logout").raise_for_status()
            except httpx.HTTPError:
                print("未能确认注销，操作可能已完成。", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except KeyboardInterrupt:
        return 130
    except (EOFError, getpass.GetPassWarning):
        print("请在支持隐藏密码输入的终端中运行。", file=sys.stderr)
    except FileExistsError:
        print("目标文件已存在，请指定新文件。", file=sys.stderr)
    except httpx.HTTPStatusError as exc:
        print(f"服务器返回 HTTP {exc.response.status_code}。", file=sys.stderr)
    except (
        httpx.HTTPError,
        WebSocketException,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ):
        print("操作未确认，请检查连接、证书及服务器状态。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
