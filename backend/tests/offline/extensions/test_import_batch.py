"""离线归档导入，校验整批冲突、写入失败和重试。"""

import asyncio
import io
import json
import os
import threading
import zipfile
from unittest.mock import AsyncMock

import pytest

from app.extensions import apply_import_plan, importer, parse_import_plan
from app.mcp import MCPConfigurationStore, MCPServerConfig
from app.skills import SkillScope, SkillStore


def _archive(*names: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for i, name in enumerate(names):
            root = f"repo/group-{i}/{name}"
            archive.writestr(
                f"{root}/SKILL.md",
                f"---\nname: {name}\ndescription: import\n---\n\nNew instructions",
            )
            archive.writestr(f"{root}/assets/data.txt", f"resource {i}")
    return buffer.getvalue()


@pytest.fixture
def batch(tmp_path, monkeypatch):
    download = AsyncMock(return_value=_archive("first", "second"))
    monkeypatch.setattr(importer, "_download_github_archive", download)
    skills = SkillStore(tmp_path / "user", tmp_path / "project")
    mcp = MCPConfigurationStore(tmp_path / "mcp.json")
    return skills, mcp, download


def _mixed_plan():
    return parse_import_plan(
        json.dumps(
            {
                "mcpServers": {
                    "skills": {
                        "command": "npx",
                        "args": ["skills", "add", "owner/repo"],
                    },
                    "new-server": {"command": "server"},
                }
            }
        )
    )


@pytest.mark.parametrize(
    "conflict", ["active", "disabled", "broken", "duplicate", "other-repo"]
)
async def test_skill_conflicts_rejected_before_first_write(
    batch, monkeypatch, conflict
) -> None:
    skills, mcp, download = batch
    plan = parse_import_plan("owner/repo")
    original = None
    if conflict == "duplicate":
        download.return_value = _archive("first", "second", "second")
    elif conflict == "other-repo":
        plan = parse_import_plan(
            json.dumps(
                {
                    "mcpServers": {
                        repo: {
                            "command": "npx",
                            "args": ["skills", "add", f"owner/{repo}"],
                        }
                        for repo in ("repo", "another")
                    }
                }
            )
        )
    else:
        root = skills.project_dir
        if conflict == "disabled":
            root /= ".disabled"
        original = root / "second" / "SKILL.md"
        original.parent.mkdir(parents=True)
        before = (
            b"existing data, even if not discoverable"
            if conflict == "broken"
            else b"---\nname: second\ndescription: original\n---\n\nKeep"
        )
        original.write_bytes(before)
    install = AsyncMock(wraps=skills.install_package)
    monkeypatch.setattr(skills, "install_package", install)
    with pytest.raises(ValueError, match="second|first"):
        await apply_import_plan(plan, skill_store=skills, mcp_store=mcp)
    install.assert_not_awaited()
    assert not (skills.project_dir / "first").exists()
    if original:
        assert original.read_bytes() == before
    assert not mcp.path.exists()


async def test_duplicate_manifest_paths_cannot_overwrite_each_other(batch) -> None:
    skills, mcp, download = batch
    buffer = io.BytesIO(_archive("first"))
    with zipfile.ZipFile(buffer, "a") as archive:
        archive.writestr("repo/group-0/first/./SKILL.md", b"replacement")
    download.return_value = buffer.getvalue()
    with pytest.raises(ValueError, match="重复.*first"):
        await apply_import_plan(
            parse_import_plan("owner/repo"), skill_store=skills, mcp_store=mcp
        )
    assert not skills.project_dir.exists()


async def test_mixed_import_detects_disabled_mcp_before_download(batch) -> None:
    skills, mcp, download = batch
    await mcp.add(MCPServerConfig(name="new_server", command="old", enabled=False))
    before = mcp.path.read_bytes()
    with pytest.raises(ValueError, match="new_server"):
        await apply_import_plan(_mixed_plan(), skill_store=skills, mcp_store=mcp)
    download.assert_not_awaited()
    assert not skills.project_dir.exists()
    assert mcp.path.read_bytes() == before


@pytest.mark.parametrize(
    "failure", ["skill-write", "after-rename", "skill-load", "mcp-write"]
)
async def test_mixed_import_rolls_back_only_new_files_and_can_retry(
    batch, monkeypatch, failure
) -> None:
    skills, mcp, _ = batch
    await skills.install(name="other", description="old", instructions="keep")
    await skills.install(
        name="first", description="old", instructions="keep", scope=SkillScope.USER
    )
    await mcp.add(MCPServerConfig(name="existing", command="old"))
    before = mcp.path.read_bytes()
    old_files = {
        path: path.read_bytes()
        for root in (skills.project_dir, skills.user_dir)
        for path in root.rglob("SKILL.md")
    }
    plan = _mixed_plan()
    replace = os.replace
    load = skills._load_metadata

    def fail_write(source, target):
        if failure == "skill-write" and target == skills.project_dir / "second":
            raise OSError("injected skill write")
        if failure == "after-rename" and target == skills.project_dir / "second":
            replace(source, target)
            raise OSError("injected after rename")
        if failure == "mcp-write" and target == mcp.path:
            assert (skills.project_dir / "second/SKILL.md").is_file()
            raise OSError("injected MCP write")
        return replace(source, target)

    def fail_load(metadata):
        if failure == "skill-load" and metadata.name == "second":
            raise OSError("injected skill load")
        return load(metadata)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_write)
        patch.setattr(skills, "_load_metadata", fail_load)
        with pytest.raises(OSError, match="injected"):
            await apply_import_plan(plan, skill_store=skills, mcp_store=mcp)
    assert set(skills.project_dir.iterdir()) == {skills.project_dir / "other"}
    assert all(path.read_bytes() == data for path, data in old_files.items())
    assert mcp.path.read_bytes() == before
    assert not mcp.restart_required("new_server")
    assert not list(mcp.path.parent.glob("*.tmp"))

    result = await apply_import_plan(plan, skill_store=skills, mcp_store=mcp)
    assert [skill["name"] for skill in result["skills"]] == ["first", "second"]
    assert result["mcp_servers"] == ["new_server"]
    assert [s.name for s in (await mcp.load()).servers] == ["existing", "new_server"]
    assert (skills.project_dir / "second/assets/data.txt").read_bytes() == b"resource 1"
    assert all(path.read_bytes() == data for path, data in old_files.items())


async def test_mixed_import_rechecks_mcp_conflict_after_download(batch) -> None:
    skills, mcp, download = batch

    async def racing_download(_source):
        await mcp.add(MCPServerConfig(name="new_server", command="other"))
        return _archive("first")

    download.side_effect = racing_download
    with pytest.raises(ValueError, match="new_server"):
        await apply_import_plan(_mixed_plan(), skill_store=skills, mcp_store=mcp)
    assert not (skills.project_dir / "first").exists()
    assert (await mcp.load()).servers[0].command == "other"


@pytest.mark.parametrize("fail", [False, True], ids=["committed", "failed"])
async def test_cancel_during_mcp_write_waits_for_real_batch_outcome(
    batch, monkeypatch, fail
) -> None:
    skills, mcp, _ = batch
    before = b'{"servers": [{"name": "existing", "command": "old"}]}'
    mcp.path.write_bytes(before)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    write = mcp._write

    def blocked_write(settings):
        started.set()
        try:
            assert release.wait(5)
            if fail:
                raise OSError("injected MCP write failure")
            write(settings)
        finally:
            finished.set()

    monkeypatch.setattr(mcp, "_write", blocked_write)
    task = asyncio.create_task(
        apply_import_plan(_mixed_plan(), skill_store=skills, mcp_store=mcp)
    )
    try:
        assert await asyncio.to_thread(started.wait, 4)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
        returned_early = task.done()
        locked = mcp._lock.locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await task
    assert not returned_early and locked
    assert finished.is_set() and task.cancelled()
    assert not mcp._lock.locked()
    assert mcp.restart_required("new_server") == (not fail)
    assert not mcp.restart_required("existing")
    if fail:
        assert isinstance(cancelled.value.__cause__, OSError)
        assert mcp.path.read_bytes() == before
        assert not list(skills.project_dir.iterdir())
    else:
        assert [s.name for s in (await mcp.load()).servers] == [
            "existing",
            "new_server",
        ]
        assert sorted(p.name for p in skills.project_dir.iterdir()) == [
            "first",
            "second",
        ]


@pytest.mark.parametrize("stage", ["precheck", "download", "recheck"])
async def test_cancel_before_mcp_write_aborts_import(batch, monkeypatch, stage) -> None:
    skills, mcp, download = batch
    entered = asyncio.Event()
    check = mcp.check_add_many

    async def pause(_value):
        entered.set()
        await asyncio.Event().wait()

    async def check_servers(servers):
        if stage == "precheck" or (stage == "recheck" and download.await_count):
            await pause(servers)
        return await check(servers)

    monkeypatch.setattr(mcp, "check_add_many", check_servers)
    if stage == "download":
        download.side_effect = pause
    task = asyncio.create_task(
        apply_import_plan(_mixed_plan(), skill_store=skills, mcp_store=mcp)
    )
    await asyncio.wait_for(entered.wait(), timeout=4)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=4)
    assert not mcp.path.exists() and not mcp.has_pending_changes
    assert not list(skills.project_dir.glob("*"))


async def test_rollback_preserves_replaced_directory(batch, monkeypatch) -> None:
    skills, mcp, _ = batch
    target = skills.project_dir / "first"

    def replace_then_fail(_settings):
        target.rename(skills.project_dir / "moved")
        target.mkdir()
        (target / "existing").write_bytes(b"keep")
        raise OSError("MCP failed")

    monkeypatch.setattr(mcp, "_write", replace_then_fail)
    with pytest.raises(OSError, match="MCP failed"):
        await apply_import_plan(_mixed_plan(), skill_store=skills, mcp_store=mcp)
    assert (target / "existing").read_bytes() == b"keep"
    assert not (skills.project_dir / "second").exists()


async def test_user_package_loads_from_target_scope_even_when_shadowed(batch) -> None:
    skills, mcp, _ = batch
    await skills.install(name="first", description="old", instructions="keep")
    result = await apply_import_plan(
        parse_import_plan("owner/repo", skill_scope=SkillScope.USER),
        skill_store=skills,
        mcp_store=mcp,
    )
    assert [item["scope"] for item in result["skills"]] == ["user", "user"]
    assert (await skills.load("first")).content == "keep"


async def test_package_paths_cannot_escape_rollback_directory(batch) -> None:
    skills, _, _ = batch
    with pytest.raises(ValueError, match="unsafe path"):
        await skills.install_package(
            files={
                "SKILL.md": b"---\nname: demo\ndescription: safe\n---\n\nBody",
                r"assets/..\..\escaped": b"must stay inside",
            }
        )
    assert not (skills.project_dir / "escaped").exists()
