"""Source desktop reload and profile isolation. No real profile or credentials."""

import asyncio
import hashlib
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import paths
from app.connectors import gmail_oauth, qqmail_auth
from app.model_settings import secrets
from app.sandbox import feed
from app.server import source_reload as reload
from app.server.workspace_host import WorkspaceHost


@pytest.mark.parametrize(
    ("mode", "managed", "source", "prefix"),
    [
        (None, False, False, "com.taskmind.source"),
        ("source", True, True, "com.taskmind.source"),
        ("1", True, False, "com.taskmind.desktop"),
        ("unknown", False, False, "com.taskmind.source"),
    ],
)
def test_startup_profiles(monkeypatch, tmp_path, mode, managed, source, prefix):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    if mode is None:
        monkeypatch.delenv("TASKMIND_DESKTOP_MANAGED", raising=False)
    else:
        monkeypatch.setenv("TASKMIND_DESKTOP_MANAGED", mode)
    profile = runpy.run_path(paths.__file__)
    assert profile["MANAGED_DESKTOP"] is managed
    assert profile["SOURCE_DESKTOP"] is source
    assert profile["BACKEND_HOME"] == (
        tmp_path / "TaskMind/Desktop/backend"
        if mode == "1" else Path(paths.__file__).resolve().parents[1]
    )

    # Evaluate each adapter at startup without changing the suite's imported classes.
    monkeypatch.setattr(paths, "CREDENTIAL_NAMESPACE", profile["CREDENTIAL_NAMESPACE"])

    def startup(module):
        config = runpy.run_path(module.__file__, run_name=module.__name__)
        return SimpleNamespace(**config)

    models, gmail, qq, sandbox = map(startup, (secrets, gmail_oauth, qqmail_auth, feed))

    class Missing(Exception):
        winerror = 1168

    read = Mock(side_effect=Missing)
    mock_api = SimpleNamespace(CRED_TYPE_GENERIC=1, CredRead=read)
    monkeypatch.setitem(sys.modules, "win32cred", mock_api)
    monkeypatch.setitem(sys.modules, "pywintypes", SimpleNamespace(error=Missing))
    monkeypatch.setattr(sys, "platform", "win32")
    assert models.WindowsCredentialSecretStore().get("provider") is None
    with pytest.raises(gmail.GmailError):
        gmail.WindowsVault().read("connection")
    assert qq.QQVault().read("connection") is None
    url = "https://feed.example.org/items"
    with pytest.raises(ValueError, match="missing"):
        sandbox._credential(url)

    # A missing entry must never trigger a read in another profile.
    key = hashlib.sha256(url.encode("ascii")).hexdigest()
    assert [call.args[0] for call in read.call_args_list] == [
        f"{prefix}.model-api-key/provider",
        f"{prefix}.gmail/connection",
        f"{prefix}.qqmail/connection",
        f"{prefix}.sandbox-feed/{key}",
    ]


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
