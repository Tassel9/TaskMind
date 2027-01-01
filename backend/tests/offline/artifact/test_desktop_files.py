"""Desktop file actions use published bytes and the active workspace only."""

import asyncio
import base64
import os
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from app.artifact import ArtifactService, SQLiteArtifactStore
from app.server.rpc.dispatcher import RpcContext
from app.server.rpc.methods import artifacts, build_dispatcher
from app.server.rpc.protocol import JsonRpcError


@pytest.fixture
async def files(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    store = SQLiteArtifactStore(tmp_path / "state.db")
    await store.initialize()
    service = ArtifactService(store, root)
    app = SimpleNamespace(workspace_root=root, artifact_service=service)
    socket = SimpleNamespace(desktop_session="active", is_closed=False)
    ctx = RpcContext(app, socket)
    dispatcher = build_dispatcher()

    async def invoke(action, item, **options):
        params = {"workspace_root": str(root), "id": item.id, **options}
        return await dispatcher.dispatch(f"artifact.{action}", params, ctx)

    return root, service, socket, invoke


async def test_preview_and_save_published_version(files):
    root, service, _, invoke = files
    original = root / "报告.md"
    original.write_bytes("# 分析\n".encode())
    item = await service.publish_file(path=original.name)
    stat = original.stat()
    assert await invoke("save", item) == {"path": original.name, "created": False}
    assert original.stat().st_mtime_ns == stat.st_mtime_ns
    original.write_bytes(b"edited")
    assert await invoke("preview", item) == {
        "kind": "markdown", "text": "# 分析\n", "truncated": False,
    }
    saved = await invoke("save", item)
    assert saved == {"path": "报告 (1).md", "created": True}
    assert original.read_bytes() == b"edited"
    assert (root / saved["path"]).read_bytes() == "# 分析\n".encode()
    assert await invoke("save", item) == {**saved, "created": False}
    (root / saved["path"]).write_bytes(b"second edit")
    assert (await invoke("preview", item))["text"] == "# 分析\n"
    assert len(list(root.iterdir())) == 2


async def test_subdirectory_deleted_and_concurrent_save(files):
    root, service, _, invoke = files
    source = root / "reports" / "notes.txt"
    source.parent.mkdir()
    source.write_bytes(b"hello")
    item = await service.publish_file(path="reports/notes.txt")
    assert await invoke("save", item) == {"path": "reports/notes.txt", "created": False}
    source.unlink()
    results = await asyncio.gather(*(invoke("save", item) for _ in range(4)))
    assert {r["path"] for r in results} == {"notes.txt"}
    assert sum(r["created"] for r in results) == 1
    assert (root / "notes.txt").read_bytes() == b"hello"


async def test_file_types_and_limits(files, monkeypatch):
    root, service, _, invoke = files
    for name, content, kind in [
        ("a.png", b"\x89PNG", "image"),
        ("a.py", b"print('ok')", "text"),
        ("a.bin", b"\0\0", "unsupported"),
    ]:
        (root / name).write_bytes(content)
        item = await service.publish_file(path=name)
        result = await invoke("preview", item)
        assert result["kind"] == kind
        if kind == "image":
            assert base64.b64decode(result["data"]) == content
    with ZipFile(root / "a.docx", "w") as doc:
        doc.writestr("word/document.xml", "<doc><p><t>Office</t></p></doc>")
    docx = await service.publish_file(path="a.docx")
    result = await invoke("preview", docx)
    assert result["kind"] == "extracted" and "Office" in result["text"]
    monkeypatch.setattr(artifacts, "_PREVIEW_LIMIT", 1)
    assert await invoke("preview", docx) == {"kind": "too_large"}
    (root / "a.docx").unlink()
    assert (await invoke("save", docx))["created"]


@pytest.mark.parametrize("action", ["preview", "save"])
async def test_reject_wrong_workspace_url_session_and_tampering(files, action):
    root, service, socket, invoke = files
    source = root / "a.txt"
    source.write_bytes(b"hello")
    item = await service.publish_file(path=source.name)
    source.unlink()
    link = await service.publish_url(url="https://example.org")
    with pytest.raises(JsonRpcError):
        await invoke(action, link)
    for extra in ({"path": "any.txt"}, {"id": "../bad"}, {"workspace_root": "old"}):
        with pytest.raises(JsonRpcError):
            await invoke(action, item, **extra)
    socket.desktop_session = None
    with pytest.raises(JsonRpcError, match="桌面主窗口"):
        await invoke(action, item)
    socket.desktop_session = "active"
    (await service.file_path(item.id)).write_bytes(b"wrong")
    with pytest.raises(JsonRpcError, match="发布记录"):
        await invoke(action, item)
    assert not list(root.iterdir())


async def test_refuse_protected_name_and_link_escape(files):
    root, service, _, invoke = files
    config = root / "AGENTS.md"
    config.write_bytes(b"rules")
    protected = await service.publish_file(path=config.name)
    config.unlink()
    with pytest.raises(JsonRpcError):
        await invoke("save", protected)
    assert not config.exists()
    folder = root / "reports"
    folder.mkdir()
    (folder / "out.txt").write_bytes(b"published")
    item = await service.publish_file(path="reports/out.txt")
    outside = root.parent / "outside"
    folder.rename(outside)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(folder))
    else:
        folder.symlink_to(outside, target_is_directory=True)
    assert await invoke("save", item) == {"path": "out.txt", "created": True}
    assert (outside / "out.txt").read_bytes() == b"published"


async def test_disconnect_before_commit_discards_staged_copy(files, monkeypatch):
    root, service, socket, invoke = files
    source = root / "report.md"
    source.write_bytes(b"snapshot")
    item = await service.publish_file(path=source.name)
    source.unlink()
    read = service.read_managed

    def switch(*args, **kwargs):
        result = read(*args, **kwargs)
        socket.desktop_session = "other workspace"
        return result

    monkeypatch.setattr(service, "read_managed", switch)
    with pytest.raises(JsonRpcError, match="工作区已变更"):
        await invoke("save", item)
    assert not list(root.iterdir())


async def test_legacy_copy_can_be_viewed_without_inventing_evidence(files):
    root, service, _, invoke = files
    source = root / "old.txt"
    source.write_bytes(b"before")
    item = await service.publish_file(path=source.name)
    source.unlink()
    legacy = item.model_copy(update={"source_path": None, "source_version": None})
    await service.store.delete_many((item.id,))
    await service.store.create(legacy)
    assert (await invoke("preview", legacy))["text"] == "before"
    assert await invoke("save", legacy) == {"path": source.name, "created": True}
    assert source.read_bytes() == b"before"
    with pytest.raises(ValueError, match="source evidence"):
        await service.readback(legacy)
