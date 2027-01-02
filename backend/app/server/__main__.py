"""TaskMind Host 入口：``python -m app.server``。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the TaskMind Host (FastAPI + JSON-RPC WebSocket)."
    )
    parser.add_argument(
        "--host", default="127.0.0.1", choices=("127.0.0.1", "localhost", "::1"),
        help="Desktop loopback only. For network access use app.server.governed.",
    )
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--database",
        help="SQLite database path (default: backend/.taskmind/taskmind.db).",
    )
    parser.add_argument("--provider", help="Model provider (default: auto-select).")
    parser.add_argument("--model", help="Override the configured model name.")
    parser.add_argument(
        "--mcp-config",
        help="Path to the MCP Server JSON configuration file.",
    )
    parser.add_argument(
        "--computer-helper",
        help=(
            "Python interpreter used to run the Windows computer helper."
        ),
    )
    parser.add_argument(
        "--disable-computer",
        action="store_true",
        help="Disable Computer Runtime even if a helper is available.",
    )
    return parser


def _application_kwargs(args: argparse.Namespace) -> dict[str, object]:
    """按同一份启动参数为每次Host实例构造依赖。"""

    from app.computer import build_computer

    application_kwargs: dict[str, object] = {}
    # 桌面切换工作区会单独指定项目库，但各工作区共用用户技能。
    # 手动指定 --database 的隔离 Host 不改写用户目录。
    if not args.database and args.host in {"127.0.0.1", "localhost"}:
        application_kwargs["install_skill_presets"] = True
    if args.database:
        application_kwargs["database"] = args.database
    if args.mcp_config:
        application_kwargs["mcp_config"] = args.mcp_config

    computer_runtime, computer_host_status = build_computer(
        helper_path=args.computer_helper,
        enabled=False if args.disable_computer else None,
    )
    application_kwargs["computer_runtime"] = computer_runtime
    application_kwargs["computer_host_status"] = computer_host_status
    return application_kwargs


async def _serve(args: argparse.Namespace) -> int:
    """运行Host；收到受控重启请求后优雅关闭并重新装配。"""

    import uvicorn

    from app.application import Application
    from app.model_settings import ModelSettingsService
    from app.paths import BACKEND_HOME, MANAGED_DESKTOP, SOURCE_DESKTOP
    from app.server.app import create_app
    from app.server.desktop_session import desktop_token
    from app.server.workspaces import WorkspaceCatalog

    stopping = False
    server: Any = None
    if MANAGED_DESKTOP:
        BACKEND_HOME.mkdir(parents=True, exist_ok=True)
        (BACKEND_HOME.parent / "workspace").mkdir(exist_ok=True)
        loop = asyncio.get_running_loop()

        def stop() -> None:
            nonlocal stopping
            stopping = True
            if server is not None:
                server.should_exit = True

        def watch_parent() -> None:
            # Electron owns the write end. EOF also handles an unexpected exit.
            try:
                os.read(sys.stdin.fileno(), 1)
            except (AttributeError, OSError, ValueError):
                pass
            if not loop.is_closed():
                loop.call_soon_threadsafe(stop)

        threading.Thread(target=watch_parent, daemon=True).start()

    while not stopping:
        restart_requested = False

        def request_restart() -> None:
            nonlocal restart_requested
            restart_requested = True
            if server is not None:
                server.should_exit = True

        workspaces = (
            WorkspaceCatalog(args.database)
            if args.host in {"127.0.0.1", "localhost"} else None
        )

        def make_workspace(root: Path | None = None) -> Application:
            kwargs = _application_kwargs(args)
            if workspaces:
                kwargs.update(workspaces.application_kwargs(root))
            return Application(
                provider=args.provider,
                model=args.model,
                model_settings_service=model_settings,
                **kwargs,
            )

        try:
            # Workspace changes retain the active model configuration until restart.
            model_settings = ModelSettingsService()
            application = make_workspace()
        except ValueError as exc:
            print(f"启动失败：{exc}", file=sys.stderr)
            return 2

        app = create_app(
            application, restart_callback=request_restart, workspaces=workspaces,
            workspace_factory=make_workspace if workspaces else None,
            discover_local=workspaces is not None,
        )
        config = uvicorn.Config(
            app,
            host=args.host,
            port=args.port,
            log_level="info",
        )
        server = uvicorn.Server(config)
        # 先占用端口，避免启动失败时覆盖仍在服务的桌面会话。
        with config.bind_socket() as listener:
            port = listener.getsockname()[1]
            with desktop_token(args.host, port) as token:
                app.state.desktop_token = token
                if MANAGED_DESKTOP:
                    # Retain the same endpoint across in-process model changes.
                    args.port = port
                    print(f"TASKMIND_PORT={port}", flush=True)
                watcher = None
                if SOURCE_DESKTOP and workspaces:
                    from app.server.source_reload import watch_source

                    watcher = asyncio.create_task(watch_source(server, app, workspaces))
                try:
                    await server.serve(sockets=[listener])
                finally:
                    if watcher and not watcher.done():
                        watcher.cancel()
                        await asyncio.gather(watcher, return_exceptions=True)
                if watcher and not watcher.cancelled() and not stopping:
                    code = watcher.result()
                    if code:
                        return code
        if stopping:
            return 0
        if not server.started and workspaces and workspaces.root != workspaces.default:
            logging.getLogger("taskmind.server").error(
                "Workspace failed to start, returning to the default folder"
            )
            workspaces.remember(workspaces.default)
            continue
        if not restart_requested:
            return 0
        logging.getLogger("taskmind.server").info(
            "Restarting TaskMind Host with saved configuration"
        )
    return 0


def main() -> int:
    args = _parser().parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        return asyncio.run(_serve(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
