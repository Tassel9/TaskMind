"""Workspace attachment RPC, file confinement and actual model/tool handoff."""

from __future__ import annotations

import base64
import re
import sys
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from app.models.types import MessageRole, ToolCall
from app.server.rpc.dispatcher import RpcContext
from app.server.rpc.methods import build_dispatcher, uploads
from app.server.rpc.protocol import INVALID_STATE, JsonRpcError, RpcErrorCode
from app.tools.builtin.read_file import ReadFileTool
from tests.offline.server.test_agent_server import (
    _model_response,
    _require_result,
    _rpc_call,
    make_app,  # noqa: F401
)


def _file(name, raw=b"data"):
    return {"name": name, "data": base64.b64encode(raw).decode("ascii")}


@pytest.fixture
def ctx(tmp_path):
    return RpcContext(
        SimpleNamespace(workspace_root=tmp_path),
        SimpleNamespace(desktop_session="local", is_closed=False),
    )


async def _upload(ctx, *files, **params):
    request = {
        "workspace_root": str(ctx.application.workspace_root),
        "files": list(files),
    }
    result = await build_dispatcher().dispatch(
        "workspace.upload", {**request, **params}, ctx
    )
    return result["files"]


async def test_explicit_attachment_vision_checks_target(ctx, tmp_path, monkeypatch):
    read = AsyncMock(return_value="模型转写".encode())
    ctx.application.image_reader = SimpleNamespace(
        target=lambda: ("cloud", "vision"), attachment=read,
    )
    monkeypatch.setattr(uploads, "_readable", lambda name, data: b"local")
    photo = _file("shot.png", b"original")
    local, = await _upload(ctx, photo)
    assert (tmp_path / local["text_path"]).read_bytes() == b"local"
    with pytest.raises(JsonRpcError):
        await _upload(ctx, photo, vision_target="cloud / changed")
    read.assert_not_awaited()
    result, = await _upload(ctx, photo, vision_target="cloud / vision")
    read.assert_awaited_once_with(b"original")
    assert (tmp_path / result["text_path"]).read_text("utf8") == "模型转写"
    read.side_effect = ValueError("private")
    with pytest.raises(JsonRpcError, match="识别失败"):
        await _upload(ctx, photo, vision_target="cloud / vision")


def test_websocket_auth_and_agent_read(make_app, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "0")
    root = tmp_path / "selected"
    monkeypatch.setattr("app.application.workspace_root_path", lambda _: root)
    app, _, adapter = make_app(responses=[])
    app.state.desktop_token = "c" * 64
    headers = {"origin": "null", "X-TaskMind-Desktop": app.state.desktop_token}
    text = "实测附件 1729"
    request = {"workspace_root": str(root), "files": [_file("数据.txt", text.encode())]}
    with TestClient(app, client=("127.0.0.1", 10032)) as client:
        with client.websocket_connect("/rpc") as unverified:
            denied, _ = _rpc_call(unverified, 1, "workspace.upload", request)
            assert denied["error"]["code"] == INVALID_STATE
            assert not (root / "uploads").exists()
        with client.websocket_connect("/rpc", headers=headers) as ws:
            result = _require_result(_rpc_call(ws, 2, "workspace.upload", request)[0])
            path = result["files"][0]["path"]
            assert re.fullmatch(r"uploads/[0-9a-f]{16}/数据\.txt", path)
            assert (root / path).read_text("utf-8") == text
            tool = ToolCall(id="read-1", name="read_file", arguments={"path": path})
            adapter.responses.extend([_model_response("", (tool,)), _model_response()])
            cid = _require_result(_rpc_call(ws, 3, "conversation.create")[0])[
                "conversation"
            ]["id"]
            content = f"请查看附件。\n\n[工作区附件]\n- {path}"
            _require_result(
                _rpc_call(
                    ws,
                    4,
                    "conversation.send",
                    {"conversation_id": cid, "content": content},
                )[0]
            )
            messages = adapter.requests[-1].messages
            assert any(
                m.content == content for m in messages if m.role == MessageRole.USER
            )
            assert any(
                text in m.content for m in messages if m.role == MessageRole.TOOL
            )


@pytest.mark.parametrize(
    "name",
    [
        "../a.txt",
        r"..\a.txt",
        r"C:\private.dat",
        "b:x",
        "bad\nname",
        "AUX.txt",
        "Lpt1",
        "con .txt",
        "NUL",
        ".env",
        "AGENTS.md",
        "sitecustomize.py",
        "mcp.json",
        "file.",
        "file ",
        "x\u202ey",
    ],
)
async def test_rejects_unsafe_names_before_writing(ctx, tmp_path, name):
    with pytest.raises(JsonRpcError) as exc:
        await _upload(ctx, _file("good.txt"), _file(name))
    assert exc.value.code == RpcErrorCode.INVALID_PARAMS
    assert not (tmp_path / "uploads").exists()


async def test_invalid_requests_do_not_write_or_echo_input(ctx, tmp_path):
    entries = [
        [],
        [_file("tiny")] * 9,
        [{"name": "bad.txt", "data": "sensitive-not-base64"}],
        [_file("large", b"x" * (8 * 1024 * 1024)), _file("one", b"1")],
    ]
    for files in entries:
        with pytest.raises(JsonRpcError) as exc:
            await _upload(ctx, *files)
        assert exc.value.code == RpcErrorCode.INVALID_PARAMS
        assert "sensitive" not in str(exc.value)
    with pytest.raises(JsonRpcError) as exc:
        await _upload(ctx, _file("a"), workspace_root=str(tmp_path / "another"))
    assert exc.value.code == INVALID_STATE
    assert not (tmp_path / "uploads").exists()


async def test_rechecks_session_after_extraction(ctx, tmp_path, monkeypatch):
    def disconnected(_name, _data):
        ctx.connection.is_closed = True
        return None

    monkeypatch.setattr(uploads, "_readable", disconnected)
    with pytest.raises(JsonRpcError) as exc:
        await _upload(ctx, _file("test.pdf"))
    assert exc.value.code == INVALID_STATE
    assert not (tmp_path / "uploads").exists()


async def test_rejects_upload_directory_link(ctx, tmp_path):
    outside = tmp_path / "other"
    outside.mkdir()
    link = tmp_path / "uploads"
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(JsonRpcError) as exc:
        await _upload(ctx, _file("test"))
    assert exc.value.code == INVALID_STATE
    assert not list(outside.iterdir())


async def test_failure_rolls_back_only_this_batch(ctx, tmp_path, monkeypatch):
    before = tmp_path / "uploads" / "existing"
    before.mkdir(parents=True)
    (before / "keep.txt").write_text("keep")
    ids = iter(["abc", "existing"])
    monkeypatch.setattr(uploads.secrets, "token_hex", lambda _: next(ids))
    with pytest.raises(JsonRpcError):
        await _upload(ctx, _file("one"), _file("two"))
    assert list(before.parent.iterdir()) == [before]
    assert (before / "keep.txt").read_text() == "keep"


async def test_same_names_and_opaque_files_retain_originals(ctx, tmp_path):
    files = [
        ("表格.csv", "单价,数量".encode()),
        ("表格.csv", "单价,数量".encode("gbk")),
        ("无效.pdf", b"corrupt PDF"),
    ]
    original, converted, opaque = await _upload(ctx, *[_file(*item) for item in files])
    for item, (_, data) in zip((original, converted, opaque), files, strict=True):
        assert (tmp_path / item["path"]).read_bytes() == data
    assert original["path"] != converted["path"]
    assert original["text_path"] == original["path"]
    assert converted["text_path"] == converted["path"] + ".txt"
    reader = ReadFileTool(tmp_path)
    assert await reader.execute({"path": converted["text_path"]}) == "单价,数量"
    assert opaque["text_path"] is None


async def test_pdf_text_copy(ctx, tmp_path):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=100)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        }
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 16 Tf 20 30 Td (TaskMind 1729) Tj ET")
    page[NameObject("/Contents")] = stream
    buf = BytesIO()
    writer.write(buf)
    (item,) = await _upload(ctx, _file("sample.pdf", buf.getvalue()))
    reader = ReadFileTool(tmp_path)
    assert "TaskMind 1729" in await reader.execute({"path": item["text_path"]})


async def test_office_text_copies(ctx, tmp_path):
    def office(name, part, xml):
        buf = BytesIO()
        with ZipFile(buf, mode="w") as archive:
            archive.writestr(part, xml)
        return _file(name, buf.getvalue())

    paragraph = "<s><p><r><t>TaskMind 1729</t></r></p></s>"
    sheet = '<s><row><c r="A1"><v>1729</v></c></row></s>'
    items = await _upload(
        ctx,
        office("文档.docx", "word/document.xml", paragraph),
        office("幻灯片.pptx", "ppt/slides/slide1.xml", paragraph),
        office("表格.xlsx", "xl/worksheets/sheet1.xml", sheet),
    )
    for item in items:
        assert "1729" in await ReadFileTool(tmp_path).execute(
            {"path": item["text_path"]}
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows OCR")
async def test_image_text_copy_with_windows_ocr(ctx, tmp_path):
    from PIL import Image, ImageDraw, ImageFont
    from winrt.windows.media.ocr import OcrEngine

    if not OcrEngine.try_create_from_user_profile_languages():
        pytest.skip("No Windows OCR language pack")
    image = Image.new("L", (480, 96), 255)
    font = ImageFont.truetype("arial.ttf", size=48)
    ImageDraw.Draw(image).text((5, 5), "TaskMind 1729", font=font, fill=0)
    buf = BytesIO()
    image.save(buf, format="PNG")
    (item,) = await _upload(ctx, _file("截图.png", buf.getvalue()))
    assert "1729" in await ReadFileTool(tmp_path).execute({"path": item["text_path"]})
