"""仅在临时目录验证桌面预置，避免触碰真实用户技能。"""

import asyncio
from inspect import signature

import pytest

from app.application import Application
from app.server.__main__ import _application_kwargs, _parser
from app.skills import SkillScope, SkillStore, presets


@pytest.fixture
def store(tmp_path, monkeypatch):
    root = tmp_path / "presets"
    root.mkdir()
    monkeypatch.setattr(presets, "PRESET_ROOT", root)
    return SkillStore(tmp_path / "user", tmp_path / "project")


def bundle(name, *, declared=None):
    folder = presets.PRESET_ROOT / name
    folder.mkdir(exist_ok=True)
    content = (
        f"---\nname: {declared or name}\ndescription: 示例\n---\n测试指令\n"
    ).encode()
    (folder / "SKILL.md").write_bytes(content)
    return content


async def test_shared_across_workspaces_and_respects_deletion(store, tmp_path):
    source = bundle("demo")
    (presets.PRESET_ROOT / "NOTICE.md").write_text("notice")
    (presets.PRESET_ROOT / "demo" / "extra.txt").write_text("ignored")
    assert await presets.install_presets(store) == ("demo",)
    skill = await store.load("demo")
    assert skill.metadata.scope is SkillScope.USER
    assert skill.metadata.location.read_bytes() == source
    assert not (skill.root / "extra.txt").exists()

    other = SkillStore(store.user_dir, tmp_path / "elsewhere")
    assert await other.load("demo")
    await other.set_enabled(name="demo", scope=SkillScope.USER, enabled=False)
    assert await presets.install_presets(store) == ()
    assert await store.load("demo") is None
    await other.delete(name="demo", scope=SkillScope.USER, enabled=False)
    bundle("later")
    assert await presets.install_presets(store) == ("later",)
    assert [entry.name for entry in await other.catalog()] == ["later"]


@pytest.mark.parametrize("scope", [SkillScope.USER, SkillScope.PROJECT])
@pytest.mark.parametrize("state", ["enabled", "disabled", "broken"])
async def test_preserves_existing_targets(store, scope, state):
    bundle("demo")
    root = store.user_dir if scope is SkillScope.USER else store.project_dir
    if state == "broken":
        (root / "demo").mkdir(parents=True)
        (root / "demo" / "SKILL.md").write_text("broken")
    else:
        await store.install(
            name="demo", description="个人版本", instructions="自定义指令", scope=scope
        )
        if state == "disabled":
            await store.set_enabled(name="demo", scope=scope, enabled=False)
    original = {p: p.read_bytes() for p in root.rglob("SKILL.md")}
    assert await presets.install_presets(store) == ()
    assert {p: p.read_bytes() for p in root.rglob("SKILL.md")} == original
    if scope is SkillScope.PROJECT:
        assert not (store.user_dir / "demo").exists()


async def test_bad_bundle_and_write_failure_do_not_block_other_skills(
    store, monkeypatch
):
    bundle("bad", declared="different")
    bundle("failure")
    bundle("good")
    install = store.install_package

    async def fail_one(**kwargs):
        if b"name: failure" in kwargs["files"]["SKILL.md"]:
            raise OSError("write failed")
        return await install(**kwargs)

    monkeypatch.setattr(store, "install_package", fail_one)
    assert await presets.install_presets(store) == ("good",)
    assert await store.load("different") is None
    monkeypatch.setattr(store, "install_package", install)
    bundle("bad")
    assert await presets.install_presets(store) == ("bad", "failure")


async def test_concurrent_start_and_cancelled_write_can_retry(store, monkeypatch):
    bundle("demo")
    staged = asyncio.Event()
    install = store.install_package

    async def pause_after_install(**kwargs):
        await install(**kwargs)
        staged.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(store, "install_package", pause_after_install)
    first = asyncio.create_task(presets.install_presets(store))
    await asyncio.wait_for(staged.wait(), 3)
    second = SkillStore(store.user_dir, store.project_dir)
    assert await presets.install_presets(second) == ()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await store.load("demo") is None
    assert await presets.install_presets(second) == ("demo",)


def test_only_default_local_desktop_host_enables_presets(monkeypatch):
    monkeypatch.setattr("app.computer.build_computer", lambda **_: (None, None))

    def enabled(*args):
        kwargs = _application_kwargs(_parser().parse_args(args))
        return kwargs.get("install_skill_presets", False)

    assert signature(Application).parameters["install_skill_presets"].default is False
    assert enabled()
    assert enabled("--host", "localhost")
    assert not enabled("--database", "isolated.db")
    assert not enabled("--host", "::1")
    # A non-loopback bind must fail before building the personal application.
    with pytest.raises(SystemExit) as rejected:
        enabled("--host", "0.0.0.0")
    assert rejected.value.code == 2
