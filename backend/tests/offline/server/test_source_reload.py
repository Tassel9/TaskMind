"""Source desktop reload and profile isolation. No real profile or credentials."""

import asyncio
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import paths
from app.server import source_reload as reload
from app.server.workspace_host import WorkspaceHost


def test_managed_source_and_installer_keep_separate_data(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("TASKMIND_DESKTOP_MANAGED", "source")
    source = runpy.run_path(paths.__file__)
    assert source["MANAGED_DESKTOP"] and source["SOURCE_DESKTOP"]
    assert source["BACKEND_HOME"] == Path(paths.__file__).resolve().parents[1]
    assert source["CREDENTIAL_NAMESPACE"] == "com.taskmind.source"

    monkeypatch.setenv("TASKMIND_DESKTOP_MANAGED", "1")
    installed = runpy.run_path(paths.__file__)
    assert installed["MANAGED_DESKTOP"] and not installed["SOURCE_DESKTOP"]
    assert installed["BACKEND_HOME"] == tmp_path / "TaskMind/Desktop/backend"
    assert installed["CREDENTIAL_NAMESPACE"] == "com.taskmind.desktop"


def application():
    return Mock(
        run_manager=SimpleNamespace(active_run_ids=[]),
        conversation_service=SimpleNamespace(inboxes=SimpleNamespace(busy=False)),
        automation_scheduler=SimpleNamespace(busy=False, pause_dispatch=Mock()),
        post_run_processor=SimpleNamespace(active_count=0),
    )


def workspace():
    state = SimpleNamespace(
        application=application(), dispatcher=SimpleNamespace(in_flight=0), hub=Mock()
    )
    app = SimpleNamespace(state=state)
    catalog = SimpleNamespace(pending=False, root=Path("current"))
    catalog.host = WorkspaceHost(app, catalog, Mock(), False)
    return app, catalog


@pytest.mark.parametrize("busy", ["run", "post_run", "approval"])
def test_reload_waits_for_retained_workspaces(busy):
    app, catalog = workspace()
    host = catalog.host
    previous = application()
    host.instances[Path("previous")] = (previous, Mock())
    previous.run_manager.active_run_ids = ["running"] if busy == "run" else []
    previous.post_run_processor.active_count = int(busy == "post_run")
    host.requests[previous] = int(busy == "approval")
    assert not reload.seal_if_idle(app, catalog)
    assert not catalog.pending
    app.state.application.automation_scheduler.pause_dispatch.assert_not_called()

    previous.run_manager.active_run_ids = []
    previous.post_run_processor.active_count = 0
    host.requests.clear()
    assert reload.seal_if_idle(app, catalog)
    assert catalog.pending


@pytest.mark.parametrize("busy", ["rpc", "run", "inbox", "automation", "switch"])
def test_busy_workspace_cannot_be_sealed(busy):
    app, catalog = workspace()
    current = app.state.application
    app.state.dispatcher.in_flight = int(busy == "rpc")
    current.run_manager.active_run_ids = ["r"] if busy == "run" else []
    current.conversation_service.inboxes.busy = busy == "inbox"
    current.automation_scheduler.busy = busy == "automation"
    catalog.pending = busy == "switch"
    assert not reload.seal_if_idle(app, catalog)
    current.automation_scheduler.pause_dispatch.assert_not_called()


@pytest.mark.parametrize("desktop", [False, True])
async def test_bad_save_and_busy_run_defer_reload_until_idle(
    monkeypatch, tmp_path, desktop,
):
    app, catalog = workspace()
    server = SimpleNamespace(started=True, should_exit=False)
    current = app.state.application
    module = tmp_path / "sample.py"

    async def batches(_source, electron, **kwargs):
        assert kwargs["yield_on_timeout"]
        yield {(2, str(tmp_path / "ignore.pyc"))}
        module.write_text("def incomplete(")
        yield {(2, str(module))}
        assert not server.should_exit and not catalog.pending
        current.run_manager.active_run_ids = ["busy"]
        module.write_text("value = 3")
        yield {(2, str(module))}
        if desktop:
            yield {(2, str(electron / "preload.ts"))}
        assert not server.should_exit and not catalog.pending
        current.run_manager.active_run_ids = []
        await asyncio.sleep(0)
        yield set()

    monkeypatch.setattr(reload, "awatch", batches)
    result = await reload.watch_source(server, app, catalog)
    assert result == (76 if desktop else 75)
    assert server.should_exit and catalog.pending
    current.automation_scheduler.pause_dispatch.assert_called_once_with()
