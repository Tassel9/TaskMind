"""Start a single-node server or maintain its local account database."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import warnings
from pathlib import Path

from app.models.errors import ModelAdapterError
from app.run.ownership import DatabaseInUseError

from .identity import IdentityStore
from .paths import local_path


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="TaskMind Server")
    cli.add_argument("--data-dir", type=Path, required=True)
    commands = cli.add_subparsers(dest="action", required=True)
    for name in ("init", "add-user", "disable-user"):
        commands.add_parser(name).add_argument("username")
    serve = commands.add_parser("serve")
    serve.add_argument("--external-workers", action="store_true")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--cert", type=Path)
    serve.add_argument("--key", type=Path)
    serve.add_argument(
        "--provider", choices=["openai", "deepseek", "qwen", "anthropic"]
    )
    return cli


def _validate(args: argparse.Namespace) -> None:
    if args.action != "serve":
        return
    if not 1 <= args.port <= 65535:
        raise ValueError("Port must be between 1 and 65535.")
    if bool(args.cert) != bool(args.key):
        raise ValueError("Provide both --cert and --key.")
    if not args.cert and args.host not in ("127.0.0.1", "::1"):
        raise ValueError("Non-loopback servers require --cert and --key for TLS.")
    if args.cert and not (args.cert.is_file() and args.key.is_file()):
        raise ValueError("TLS certificate or key file missing.")


def main() -> int:
    import uvicorn

    from .app import create_server

    args = parser().parse_args()
    try:
        _validate(args)
        # Only this server process and its local maintenance commands need access.
        if os.name == "posix":
            os.umask(0o077)
        root = local_path(args.data_dir)
        path = root / "accounts.sqlite3"
        if args.action != "init" and not path.is_file():
            raise ValueError("Initialize the server with init first.")
        store = IdentityStore(path)
        if args.action == "serve":
            if not store.initialized():
                raise ValueError("Initialize the server with init first.")
            options = {"external_workers": True} if args.external_workers else {}
            app = create_server(root, provider=args.provider, **options)
            uvicorn.run(
                app,
                host=args.host,
                port=args.port,
                workers=1,
                ssl_certfile=str(args.cert) if args.cert else None,
                ssl_keyfile=str(args.key) if args.key else None,
                proxy_headers=False,
                access_log=False,
                ws_max_size=64 * 1024,
                ws_max_queue=16,
                ws_per_message_deflate=False,
            )
            return 0
        if args.action == "disable-user":
            store.disable(args.username)
            print("Account disabled. All its sessions have been revoked.")
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass("Password: ")
                if password != getpass.getpass("Confirm password: "):
                    raise ValueError("Passwords do not match.")
            create = store.bootstrap if args.action == "init" else store.create_user
            user = create(args.username, password)
            print(f"Created {user.username} with private workspace {user.workspace_id}")
        return 0
    except (ModelAdapterError, DatabaseInUseError):
        print(
            "Check the server model configuration and data directory.", file=sys.stderr
        )
    except (OSError, EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print("Server command could not complete.", file=sys.stderr)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
