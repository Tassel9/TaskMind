"""Restart only the source desktop, after all workspaces are idle."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from watchfiles import awatch

# The desktop launcher interprets these codes after the Host releases its locks.
RELOAD_HOST = 75
RELOAD_DESKTOP = 76


def seal_if_idle(app: Any, catalog: Any) -> bool:
    """Check and stop admission in one event-loop turn, as for workspace.switch."""
    host = catalog.host
    if not host or catalog.pending or app.state.dispatcher.in_flight:
        return False
    # A switch keeps the previous workspace alive until its runs, approval
    # requests and post-run memory writes finish. Reloading stops the whole Host.
    if any(
        host.busy(instance) or instance.post_run_processor.active_count
        for instance, _ in host.instances.values()
    ):
        return False
    catalog.pending = True
    host.current.automation_scheduler.pause_dispatch()
    return True


def valid_changes(paths: set[Path]) -> bool:
    for path in paths:
        if path.suffix == ".py" and path.is_file():
            try:
                compile(path.read_bytes(), str(path), "exec")
            except (SyntaxError, OSError, ValueError):
                logging.getLogger(__name__).warning("Waiting for a valid %s", path.name)
                return False
    return True


async def watch_source(server: Any, app: Any, catalog: Any) -> int:
    source = Path(__file__).resolve().parents[1]
    electron = source.parents[1] / "desktop" / "electron"
    pending: set[Path] = set()
    ready = False
    async for changes in awatch(
        source, electron, step=350, debounce=1500, rust_timeout=600,
        yield_on_timeout=True,
    ):
        if server.should_exit:
            break
        changed = {
            Path(name) for _, name in changes
            if name.endswith((".py", ".ts", ".md", ".txt"))
        }
        if changed:
            pending.update(changed)
            ready = await asyncio.to_thread(valid_changes, pending.copy())
        if (
            ready and server.started and not server.should_exit
            and seal_if_idle(app, catalog)
        ):
            server.should_exit = True
            if any(path.is_relative_to(electron) for path in pending):
                return RELOAD_DESKTOP
            return RELOAD_HOST
    return 0
