"""从用户指令到工作区回读，文件名中的描述词必须保留。"""

import hashlib

import pytest

from app.models.types import ToolCall
from app.verification import DeliveryRequirement, parse_delivery_requirement
from tests.offline.verification.test_runtime_verification import batch
from tests.offline.verification.test_runtime_verification import env as env

TRUNCATED_NAMES = {
    "文件清单.md": "清单.md",
    "文件夹说明.txt": "夹说明.txt",
    "一个故事.md": "故事.md",
}


@pytest.mark.parametrize("path", TRUNCATED_NAMES)
@pytest.mark.parametrize(
    "command", ["创建 {}", "创建{}", "创建“{}”", "创建 `{}`", '创建"{}"']
)
def test_full_filename_after_action(command, path):
    assert parse_delivery_requirement(command.format(path)) == DeliveryRequirement(
        path=path, create=True, require_write=True
    )


@pytest.mark.parametrize(
    "text,path",
    [
        ("创建 文件 清单.md", "清单.md"),
        ("新建一个 文件清单.md", "文件清单.md"),
        ("创建一个文件 文件夹说明.txt", "文件夹说明.txt"),
        ("创建文件‘一个故事.md’", "一个故事.md"),
        ("创建名为 文件清单.md", "文件清单.md"),
        ("创建一个名为文件清单.md", "文件清单.md"),
        ("创建一个名为“一个故事.md”", "一个故事.md"),
        ("创建“名为文件清单.md”", "名为文件清单.md"),
        ("创建文件.md", "文件.md"),
        ("创建文件/一个故事.md", "文件/一个故事.md"),
        ("创建名为/文件清单.md", "名为/文件清单.md"),
        ("创建一个文件清单.md", "一个文件清单.md"),
        ("创建 文件report.md", "文件report.md"),
        ("创建文件清单.v2.md", "文件清单.v2.md"),
        ("创建“文件清单.md和一个故事.md”", "文件清单.md和一个故事.md"),
        ("Please create a new file report.md", "report.md"),
        ("Create a file '文件清单.md'", "文件清单.md"),
    ],
)
def test_create_descriptors_and_literal_names(text, path):
    assert parse_delivery_requirement(text) == DeliveryRequirement(
        path=path, create=True, require_write=True
    )


@pytest.mark.parametrize(
    "text,path",
    [
        ("发布现有 文件清单.md", "文件清单.md"),
        ("发布已有文件“文件夹说明.txt”", "文件夹说明.txt"),
        ("发布现有的一个故事.md", "一个故事.md"),
        ("发布已有的 文件清单.md", "文件清单.md"),
        ("发布已有记录.md", "已有记录.md"),
        ("发布 现有资料.txt", "现有资料.txt"),
        ("发布“现有的一个故事.md”", "现有的一个故事.md"),
        ("Publish the existing file report.md", "report.md"),
    ],
)
def test_publish_existing_descriptor_or_literal_name(text, path):
    assert parse_delivery_requirement(text) == DeliveryRequirement(
        path=path, publish=True
    )


@pytest.mark.parametrize(
    "text",
    [
        "创建 文件清单.md，另建 一个故事.md",
        "创建文件夹说明.txt 和 文件清单.md",
        "创建文件清单.md和一个故事.md",
        "创建 文件夹说明.txt或文件清单.md",
        "创建“一个故事.md”或者“文件清单.md”",
        "创建一个文件 ../文件清单.md",
    ],
)
def test_ambiguous_or_unsafe_targets_are_not_bound(text):
    assert parse_delivery_requirement(text) is None


@pytest.mark.parametrize("path", TRUNCATED_NAMES)
@pytest.mark.parametrize("truncated", [False, True])
async def test_runtime_verifies_only_the_requested_filename(env, path, truncated):
    content = "请发布 b.md？"
    written = TRUNCATED_NAMES[path] if truncated else path
    write = ToolCall(
        id="w", name="write_file", arguments={"path": written, "content": content}
    )
    publish = ToolCall(id="p", name="artifact_publish", arguments={"path": written})
    runtime, _ = env.runtime(batch(write, publish))
    result = await runtime.run(f"创建 {path}，内容恰为“{content}”，禁止发布。")

    assert result.ok and result.tool_calls[0].result.success
    assert not result.tool_calls[1].result.success
    assert not await env.store.list(run_id=result.run_id)
    data = (env.ws / written).read_bytes()
    assert data == content.encode()
    report = result.verification
    assert report.path == path
    checks = {check.name: check.status for check in report.checks}
    assert checks["publication"] == "satisfied"
    if truncated:
        assert not (env.ws / path).exists()
        assert report.status == checks["file"] == "unsatisfied"
        assert not report.operation_ids and report.sha256 is None
    else:
        assert report.status == checks["file"] == "satisfied"
        assert checks["write"] == checks["content"] == "satisfied"
        assert report.sha256 == hashlib.sha256(data).hexdigest()


async def test_final_readback_detects_changed_exact_content(env):
    path = "文件清单.md"
    write = ToolCall(
        id="w", name="write_file", arguments={"path": path, "content": "清单"}
    )
    runtime, adapter = env.runtime(batch(write))
    target = env.ws / path

    async def change_after_write(request, **_):
        if adapter.requests:
            assert target.read_bytes() == "清单".encode()
            target.write_bytes("清单\n".encode())
        return await adapter.complete(request)

    adapter.complete_stream = change_after_write
    result = await runtime.run("禁止发布，只创建文件清单.md，内容恰为“清单”。")
    report = result.verification
    assert result.ok and result.tool_calls[0].result.success
    data = target.read_bytes()
    assert data == "清单\n".encode()
    assert report.path == path and report.sha256 == hashlib.sha256(data).hexdigest()
    checks = {check.name: check.status for check in report.checks}
    assert checks["file"] == checks["publication"] == "satisfied"
    assert report.status == checks["content"] == "unsatisfied"
