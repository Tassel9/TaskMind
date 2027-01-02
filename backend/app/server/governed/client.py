"""One-command client for the independent, authenticated TaskMind server."""

import argparse
import getpass
import inspect
import json
import os
import re
import ssl
import sys
import time
import warnings
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from .device_local import target_scope
from .paths import local_path, regular_file

# websockets 15 added implicit proxy discovery. Keep credentials off proxies.
_DIRECT = {"proxy": None} if "proxy" in inspect.signature(connect).parameters else {}
_METHODS = {
    "team.list": (),
    "team.create": ("name",),
    "team.members": (),
    "team.set_member": ("username_target", "role"),
    "team.remove": ("username_target",),
    "team.transfer": ("username_target",),
    "team.transfer_job": ("job_id", "username_target"),
    "team.service_create": ("name",),
    "team.service_revoke": ("username_target",),
    "team.quota": ("quota",),
    "team.audit": (),
    "cluster.status": (),
    "cluster.drain": ("worker_id",),
    "cluster.resume": ("worker_id",),
    "cluster.disable": ("worker_id",),
    "job.events": (),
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
    identity = parser.add_mutually_exclusive_group(required=True)
    identity.add_argument("--username")
    identity.add_argument("--service-token-file", type=Path)
    parser.add_argument("--workspace", help="团队工作区 ID，个人空间留空")
    commands = parser.add_subparsers(dest="command", required=True)
    for method, names in _METHODS.items():
        command = commands.add_parser(method)
        for name in names:
            command.add_argument(name, type=int if name == "quota" else str)
        if method == "team.create":
            org = command.add_mutually_exclusive_group()
            org.add_argument("--organization")
            org.add_argument("--organization-id")
            command.add_argument("--quota", type=int)
        if method == "team.service_create":
            command.add_argument("--ttl-seconds", type=int)
            command.add_argument("--output", type=Path, required=True)
        if method in {"team.audit", "job.events"}:
            command.add_argument("--limit", type=int, default=100)
            command.add_argument(
                "--after" if method == "job.events" else "--offset", type=int, default=0
            )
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


def _params(args: argparse.Namespace) -> dict:
    params = {name: getattr(args, name) for name in _METHODS[args.command]}
    if "username_target" in params:
        params["username"] = params.pop("username_target")
    for field in (
        "organization",
        "organization_id",
        "quota",
        "ttl_seconds",
        "limit",
        "after",
        "offset",
    ):
        value = getattr(args, field, None)
        if value is not None:
            params[field] = value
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
    return params


def _check_reply(frame):
    if (
        not isinstance(frame, dict)
        or frame.get("jsonrpc") != "2.0"
        or frame.get("id") != 1
        or ("result" in frame) == ("error" in frame)
    ):
        raise ValueError("Invalid RPC reply")
    if "error" in frame:
        error = frame["error"]
        code = error.get("code") if isinstance(error, dict) else None
        status = f"（RPC {code}）" if type(code) is int else ""
        raise _Rejected(status)
    return frame["result"]


class _Rejected(Exception):
    """Only a numeric error code can be shown to the operator."""


def _http_call(http, method, params):
    reply = http.post(
        "/rpc",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=30,
    )
    reply.raise_for_status()
    return _check_reply(reply.json())


def _private_file(path):
    """Exclusively reserve the credential file before asking for an identity."""
    if os.name != "nt":
        flags = os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW
        return os.fdopen(os.open(path, flags, 0o600), "wb")

    # The Windows CRT ignores POSIX mode bits. Set an owner-only DACL at
    # creation, without inheriting permissions from the destination folder.
    import msvcrt

    import ntsecuritycon as rights
    import pywintypes
    import win32api
    import win32file
    import win32security as sec

    try:
        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), rights.TOKEN_QUERY)
        try:
            sid = sec.GetTokenInformation(token, sec.TokenUser)[0]
        finally:
            token.Close()
        acl = sec.ACL()
        acl.AddAccessAllowedAce(sec.ACL_REVISION, rights.FILE_ALL_ACCESS, sid)
        descriptor = sec.SECURITY_DESCRIPTOR()
        descriptor.SetSecurityDescriptorDacl(True, acl, False)
        descriptor.SetSecurityDescriptorControl(
            sec.SE_DACL_PROTECTED, sec.SE_DACL_PROTECTED
        )
        attributes = pywintypes.SECURITY_ATTRIBUTES()
        attributes.SECURITY_DESCRIPTOR = descriptor
        handle = win32file.CreateFile(
            str(path),
            win32file.GENERIC_WRITE,
            0,
            attributes,
            win32file.CREATE_NEW,
            win32file.FILE_ATTRIBUTE_NORMAL,
            None,
        )
        fd = msvcrt.open_osfhandle(int(handle), os.O_WRONLY | os.O_BINARY)
        handle.Detach()
        return os.fdopen(fd, "wb")
    except pywintypes.error as exc:
        if exc.winerror in (80, 183):
            raise FileExistsError from None
        raise OSError("Cannot secure credential file") from None


def _read_token(path):
    path = local_path(path)
    target_scope(path)
    regular_file(path)
    with path.open("rb") as source:
        info = os.fstat(source.fileno())
        if not os.path.samestat(info, path.lstat()) or info.st_nlink != 1:
            raise ValueError("Credential changed")
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise PermissionError("Private permissions required")
        raw = source.read(46)
    if not re.fullmatch(rb"[a-zA-Z0-9_-]{43}(?:\r?\n)?", raw):
        raise ValueError("Invalid service token")
    return raw.strip().decode("ascii")


def _issue(http, args, params):
    path = local_path(args.output)
    scope = target_scope(path)
    file = _private_file(path)
    info = os.fstat(file.fileno())
    username = None
    try:
        with file:
            result = _http_call(http, args.command, params)
            username = result["username"]
            token = result["token"]
            if not isinstance(token, str) or not re.fullmatch(
                r"[a-zA-Z0-9_-]{43}", token
            ):
                raise ValueError("Invalid token")
            public = {
                key: result[key]
                for key in ("user_id", "username", "workspace_id", "expires_at")
            }
            if public["workspace_id"] != args.workspace or token in json.dumps(public):
                raise ValueError("Invalid service response")
            if target_scope(path) != scope or not os.path.samestat(info, path.lstat()):
                raise ValueError("Credential path changed")
            regular_file(path)
            file.write(token.encode("ascii"))
            file.flush()
            os.fsync(file.fileno())
        return public
    except BaseException:
        # Never remove a different file if the selected destination changed.
        with suppress(OSError):
            if os.path.samestat(info, path.lstat()):
                path.unlink()
        if username:
            try:
                reply = _http_call(http, "team.service_revoke", {"username": username})
                if reply.get("ok") is not True:
                    raise ValueError
            except Exception:
                print("无法确认服务身份已撤销，请核对团队成员。", file=sys.stderr)
        raise


def _rpc(args: argparse.Namespace, auth: str, tls: ssl.SSLContext | None) -> int:
    url = args.url.copy_with(scheme="wss" if tls else "ws", path="/rpc")
    headers = {"Authorization": auth}
    if args.workspace:
        headers["X-TaskMind-Workspace"] = args.workspace
    with connect(str(url), ssl=tls, additional_headers=headers, **_DIRECT) as socket:
        if args.command == "watch":
            for frame in socket:
                print(json.dumps(json.loads(frame), ensure_ascii=False), flush=True)
            return 0
        params = _params(args)
        request = {"jsonrpc": "2.0", "id": 1, "method": args.command, "params": params}
        socket.send(json.dumps(request))
        deadline = time.monotonic() + (150 if args.command == "agent.run" else 30)
        while True:
            frame = json.loads(socket.recv(timeout=deadline - time.monotonic()))
            if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                raise ValueError("Invalid RPC reply")
            if frame.get("id") != 1:
                continue  # Workspace notifications can arrive before our reply.
            print(json.dumps(_check_reply(frame), ensure_ascii=False))
            return 0


def _run(args: argparse.Namespace) -> int:
    if args.command == "writer.memory.set":
        # Keep private content out of the shell history and process arguments.
        args.text = "" if args.clear else input("输入一行写作偏好，最多 1000 字 ")
        if not args.clear and not args.text.strip():
            print("内容为空。如需清空，请指定 --clear。", file=sys.stderr)
            return 1
    if args.workspace is not None and not re.fullmatch("[a-f0-9]{32}", args.workspace):
        raise ValueError
    if (
        args.command.startswith("team.")
        and args.command not in {"team.create", "team.list"}
        and not args.workspace
    ):
        print("请用 --workspace 指定团队工作区。", file=sys.stderr)
        return 1
    if args.command == "team.service_create" and os.path.lexists(
        local_path(args.output)
    ):
        raise FileExistsError
    tls = None
    if args.url.scheme == "https":
        tls = ssl.create_default_context(cafile=args.ca_file)
    with httpx.Client(
        base_url=args.url, verify=tls or True, follow_redirects=False, trust_env=False
    ) as http:
        if args.service_token_file:
            token = _read_token(args.service_token_file)
        else:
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
        if args.workspace:
            http.headers["X-TaskMind-Workspace"] = args.workspace
        try:
            if args.command == "download":
                _download(http, args.artifact_id, args.output)
                return 0
            if (
                args.command.startswith(("team.", "cluster."))
                or args.command == "job.events"
            ):
                # Ownership transfer rotates the caller's membership. Its old
                # WebSocket closes immediately, so collect this reply over HTTP.
                params = _params(args)
                if args.command == "team.service_create":
                    result = _issue(http, args, params)
                else:
                    result = _http_call(http, args.command, params)
                print(json.dumps(result, ensure_ascii=False))
                return 0
            return _rpc(args, auth, tls)
        finally:
            try:
                if not args.service_token_file:
                    http.headers.pop("X-TaskMind-Workspace", None)
                    http.post("/auth/logout").raise_for_status()
            except httpx.HTTPError:
                print("未能确认注销，操作可能已完成。", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except KeyboardInterrupt:
        return 130
    except PermissionError:
        print("请检查文件权限，服务凭据应仅允许当前账号读取。", file=sys.stderr)
    except (EOFError, getpass.GetPassWarning):
        print("请在支持隐藏密码输入的终端中运行。", file=sys.stderr)
    except _Rejected as exc:
        print(f"操作未获准{exc}，请检查参数和状态。", file=sys.stderr)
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
