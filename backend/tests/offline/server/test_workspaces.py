"""Desktop root changes rebind real tools, without moving any user files."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.application import Application
from app.server.app import create_app
from app.server.rpc import INVALID_STATE, JsonRpcError, RpcContext, build_dispatcher
from app.server.workspaces import WorkspaceCatalog
from tests.offline.server.test_agent_server import (
    _require_result,
    _rpc_call,
    make_app,  # noqa: F401
)


def catalog(tmp_path):
    return WorkspaceCatalog(tmp_path / "state" / "tm.db", default=tmp_path / "home")


def test_history_survives_more_than_ten_projects_and_return_to_default(tmp_path):
    book = catalog(tmp_path)
    paths = [tmp_path / f"test-{i}" for i in range(13)]
    for path in paths:
        path.mkdir()
        book.remember(path)
    book.remember(paths[2])
    book.remember(book.default)
    restored = catalog(tmp_path)
    assert restored.root == book.default
    assert restored.recent == [paths[2], *[p for p in reversed(paths) if p != paths[2]]]


def test_switch_without_restart_preserves_runs_and_separates_databases(
    make_app, tmp_path, monkeypatch,  # noqa: F811
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    book = catalog(tmp_path)
    other = tmp_path / "project"
    bad = tmp_path / "unavailable"
    for path in (book.default, other, bad):
        path.mkdir()
        (path / "note.txt").write_text(path.name, encoding="utf8")

    def build(root):
        if root == bad:
            raise OSError("simulated failure")
        _, template, _ = make_app()
        return Application(
            registry=template.registry, provider="fake", model="fake-model",
            skills_user_dir=tmp_path / "user", mcp_config=tmp_path / "mcp.json",
            **{
                "memory_dir": tmp_path / "mem", "tasks_dir": tmp_path / "tasks",
                "skills_project_dir": tmp_path / "skills",
                "skill_learning_settings": template._skill_learning_settings,
                **book.application_kwargs(root),
            },
        )

    original = build(book.root)
    server = create_app(original, workspaces=book, workspace_factory=build)
    server.state.desktop_token = "a" * 64
    desktop = {"origin": "null", "X-TaskMind-Desktop": "a" * 64}
    with TestClient(server, client=("127.0.0.1", 10032)) as client:
        with client.websocket_connect("/rpc", headers=desktop) as ws:
            def call(method, **params):
                return _require_result(_rpc_call(ws, 1, method, params)[0])

            def switch(path):
                return call("workspace.switch", current=str(book.root), path=str(path))

            old = call("conversation.create")["conversation"]["id"]
            assert call("workspace.get")["live_switch"]
            # Keep a real long-running RPC on the same socket while switching.
            entered, finish = asyncio.Event(), asyncio.Event()

            async def running(params, ctx):
                entered.set()
                await finish.wait()
                return str(ctx.application.workspace_root)

            server.state.dispatcher.register("test.running", running)
            ws.send_json({"id": 99, "method": "test.running", "jsonrpc": "2.0"})
            client.portal.call(asyncio.wait_for, entered.wait(), 3)
            approval = {"origin": "null", "X-TaskMind-Approval": "a" * 64}
            with client.websocket_connect("/rpc", headers=approval) as peer:
                _require_result(_rpc_call(peer, 20, "approval.list")[0])
                response = switch(other)
                with pytest.raises(WebSocketDisconnect) as closed:
                    peer.receive_json()
                assert closed.value.code == 1012
            with client.websocket_connect("/rpc", headers=approval) as peer:
                _require_result(_rpc_call(peer, 21, "approval.list")[0])
                assert "error" in _rpc_call(peer, 22, "conversation.list")[0]
            assert response["background"] == [str(book.default)]
            assert response["root"] == str(other)
            assert response["recent"] == [str(other), str(book.default)]
            assert catalog(tmp_path).recent == [other, book.default]
            assert not response["switching"]
            active = server.state.application
            assert active is not original
            assert not original.mandates.foreground and active.mandates.foreground
            error = _rpc_call(ws, 3, "system.restart")[0]["error"]
            assert "其他工作区" in error["message"]
            read = active.tool_registry.get("read_file")
            assert client.portal.call(read.execute, {"path": "note.txt"}) == other.name
            assert call("conversation.list")["count"] == 0
            client.portal.call(finish.set)
            assert ws.receive_json()["result"] == str(book.default)
            for params in (
                {"current": str(book.default), "path": str(other)},
                {"current": str(other), "path": str(bad)},
            ):
                assert "error" in _rpc_call(ws, 2, "workspace.switch", params)[0]
                assert call("workspace.get")["root"] == str(other)
                assert catalog(tmp_path).root == other
            switch(book.default)
            assert server.state.application is original and original.mandates.foreground
            assert call("conversation.list")["conversations"][0]["id"] == old
            assert call("workspace.get")["background"] == []
            assert catalog(tmp_path).recent == [other]
            third = tmp_path / "third"
            third.mkdir()
            post_run = asyncio.Event()
            client.portal.call(original.post_run_processor.submit, post_run.wait)
            switch(third)
            assert other not in book.host.instances and original._started
            assert switch(other)["recent"] == [
                str(other), str(third), str(book.default)
            ]
            assert server.state.application is not active and not active._started
            assert original._started and original.post_run_processor.active_count
            client.portal.call(post_run.set)
            assert switch(book.default)["root"] == str(book.default)
            assert server.state.application is original
    assert not original._started and not active._started


def test_catalog_validation_missing_and_malformed(tmp_path):
    first = catalog(tmp_path)
    first.index.parent.mkdir()
    first.index.write_text("not json")
    assert catalog(tmp_path).root == first.default
    project = tmp_path / "第二个项目"
    project.mkdir()
    for path in [
        "", "relative", str(first.index), str(first.index.parent),
        str(tmp_path), str(tmp_path / "missing"), r"\\host\share", "\x00",
    ]:
        with pytest.raises(ValueError):
            first.validate(path)
    first.remember(project)
    second = catalog(tmp_path)
    assert second.root == project
    assert second.application_kwargs()["database"] != first.base
    assert not list(project.iterdir())
    project.rmdir()
    assert catalog(tmp_path).root == first.default


async def test_switch_seals_admission_and_preserves_previous_scope(tmp_path):
    book = catalog(tmp_path)
    dispatcher = build_dispatcher(book)
    connection = SimpleNamespace(desktop_session="test", is_closed=False)
    stopped = asyncio.Event()
    host = SimpleNamespace(
        host_restart_callback=stopped.set,
        run_manager=SimpleNamespace(active_run_ids=["1"]),
        conversation_service=SimpleNamespace(inboxes=SimpleNamespace(busy=False)),
        automation_scheduler=SimpleNamespace(busy=False, pause_dispatch=lambda: None),
    )
    ctx = RpcContext(host, connection)
    project = tmp_path / "videos"
    project.mkdir()
    params = {"current": str(book.default), "path": str(project)}

    async def switch():
        return await dispatcher.dispatch("workspace.switch", params, ctx)

    with pytest.raises(JsonRpcError, match="任务"):
        await switch()
    host.run_manager.active_run_ids.clear()
    host.conversation_service.inboxes.busy = True
    with pytest.raises(JsonRpcError, match="任务"):
        await switch()
    host.conversation_service.inboxes.busy = False
    params["current"] = "stale"
    with pytest.raises(JsonRpcError, match="变更"):
        await switch()
    assert not book.index.exists()
    params["current"] = str(book.default)
    assert (await switch())["switching"]
    assert book.root == book.default
    with pytest.raises(JsonRpcError, match="重连"):
        await dispatcher.dispatch("conversation.create", {}, ctx)
    await asyncio.wait_for(stopped.wait(), timeout=2)
    assert catalog(tmp_path).root == project


def test_desktop_only_and_real_application_isolation(
    make_app, tmp_path, monkeypatch,  # noqa: F811
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    book = catalog(tmp_path)
    book.default.mkdir()
    other = tmp_path / "第二个项目"
    other.mkdir()
    _, fixture, _ = make_app()
    desktop = {"origin": "null", "X-TaskMind-Desktop": "a" * 64}
    approval = {"origin": "null", "X-TaskMind-Approval": "a" * 64}
    for folder, expected_count in [(book.default, 0), (other, 0), (book.default, 1)]:
        book.remember(folder)
        book = catalog(tmp_path)
        options = {
            "memory_dir": tmp_path / "home-memory",
            "skills_project_dir": tmp_path / "home-skills",
            "tasks_dir": tmp_path / "home-tasks",
            "skill_learning_settings": fixture._skill_learning_settings,
            **book.application_kwargs(),
        }
        app = Application(
            registry=fixture.registry, provider="fake", model="fake-model",
            skills_user_dir=tmp_path / "user", mcp_config=tmp_path / "mcp.json",
            **options,
        )
        server = create_app(app, restart_callback=lambda: None, workspaces=book)
        server.state.desktop_token = "a" * 64
        (folder / "note.txt").write_text(folder.name, encoding="utf-8")
        with TestClient(server, client=("127.0.0.1", 10032)) as client:
            read = app.tool_registry.get("read_file")
            assert client.portal.call(read.execute, {"path": "note.txt"}) == folder.name
            if folder == book.default:
                with client.websocket_connect("/rpc") as ws:
                    error = _rpc_call(ws, 1, "workspace.get")[0]["error"]
                    assert error["code"] == INVALID_STATE
            else:
                with pytest.raises(WebSocketDisconnect):
                    with client.websocket_connect("/rpc"):
                        pass
            with client.websocket_connect("/rpc", headers=approval) as ws:
                _require_result(_rpc_call(ws, 1, "approval.list")[0])
                assert "error" in _rpc_call(ws, 2, "conversation.list")[0]
            with client.websocket_connect("/rpc", headers=desktop) as ws:
                info = _require_result(_rpc_call(ws, 1, "workspace.get")[0])
                assert info["root"] == str(folder)
                listing = _require_result(_rpc_call(ws, 2, "conversation.list")[0])
                assert listing["count"] == expected_count
                _require_result(_rpc_call(ws, 3, "conversation.create")[0])
