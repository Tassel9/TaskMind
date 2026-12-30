"""Desktop 扩展管理：Skill 安装与 MCP JSON 写入离线测试。"""

from __future__ import annotations

import io
import json
import sys
import zipfile
from types import SimpleNamespace

import pytest

from app.extensions import (
    ExtensionImportError,
    apply_import_plan,
    importer,
    parse_import_plan,
)
from app.mcp import MCPConfigurationStore, MCPServerConfig, MCPServerStatus, models
from app.sandbox import supervisor
from app.sandbox.windows import BACKEND, WindowsSandboxBackend
from app.server.rpc.dispatcher import RpcContext, RpcDispatcher
from app.server.rpc.methods import extensions
from app.server.rpc.protocol import JsonRpcError
from app.skills import SkillScope, SkillStore


@pytest.mark.asyncio
async def test_skill_install_generates_valid_markdown_and_catalog(tmp_path) -> None:
    store = SkillStore(
        user_dir=tmp_path / "user",
        project_dir=tmp_path / "project",
    )
    await store.initialize()

    installed = await store.install(
        name="release-check",
        description="发布前检查：冒号也应被正确转义",
        instructions="# Release Check\n\n1. 运行测试。\n2. 检查差异。",
        scope=SkillScope.PROJECT,
    )

    assert installed.metadata.name == "release-check"
    assert installed.metadata.scope is SkillScope.PROJECT
    text = (tmp_path / "project/release-check/SKILL.md").read_text("utf-8")
    assert "name: release-check" in text
    assert "# Release Check" in text
    assert [item.name for item in await store.catalog()] == ["release-check"]


@pytest.mark.asyncio
async def test_skill_install_rejects_duplicate_without_changing_file(tmp_path) -> None:
    store = SkillStore(
        user_dir=tmp_path / "user",
        project_dir=tmp_path / "project",
    )
    await store.initialize()
    await store.install(
        name="demo",
        description="原描述",
        instructions="原指令",
    )
    path = tmp_path / "project/demo/SKILL.md"
    before = path.read_bytes()

    with pytest.raises(ValueError, match="already exists"):
        await store.install(
            name="demo",
            description="新描述",
            instructions="新指令",
        )

    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_skill_disable_enable_and_delete_are_scope_safe(tmp_path) -> None:
    store = SkillStore(
        user_dir=tmp_path / "user",
        project_dir=tmp_path / "project",
    )
    await store.initialize()
    await store.install(
        name="demo",
        description="演示",
        instructions="演示步骤",
        scope=SkillScope.PROJECT,
    )

    disabled = await store.set_enabled(
        name="demo",
        scope=SkillScope.PROJECT,
        enabled=False,
    )
    assert disabled.enabled is False
    assert await store.catalog() == ()
    assert (tmp_path / "project/.disabled/demo/SKILL.md").is_file()
    managed = await store.managed_catalog()
    assert [(item.metadata.name, item.enabled) for item in managed] == [
        ("demo", False),
    ]
    assert store.diagnostics() == ()

    enabled = await store.set_enabled(
        name="demo",
        scope=SkillScope.PROJECT,
        enabled=True,
    )
    assert enabled.enabled is True
    assert [item.name for item in await store.catalog()] == ["demo"]

    await store.delete(
        name="demo",
        scope=SkillScope.PROJECT,
        enabled=True,
    )
    assert await store.managed_catalog() == ()


@pytest.mark.asyncio
async def test_mcp_configuration_store_writes_valid_json_and_preserves_entries(
    tmp_path,
) -> None:
    path = tmp_path / "mcp.json"
    store = MCPConfigurationStore(path)
    await store.add(
        MCPServerConfig(
            name="filesystem",
            command="npx",
            args=("-y", "@modelcontextprotocol/server-filesystem", "/tmp/work"),
        )
    )
    await store.add(
        MCPServerConfig(
            name="weather",
            command="uvx",
            args=("weather-mcp",),
            env={"WEATHER_API_KEY": "${WEATHER_API_KEY}"},
            permission="allowed",
        )
    )

    payload = json.loads(path.read_text("utf-8"))
    assert [item["name"] for item in payload["servers"]] == [
        "filesystem",
        "weather",
    ]
    assert payload["servers"][1]["args"] == ["weather-mcp"]
    assert payload["servers"][1]["env"] == {"WEATHER_API_KEY": "${WEATHER_API_KEY}"}


@pytest.mark.asyncio
async def test_mcp_configuration_store_disable_enable_and_delete(tmp_path) -> None:
    store = MCPConfigurationStore(tmp_path / "mcp.json")
    await store.add(MCPServerConfig(name="demo", command="server"))

    disabled = await store.set_enabled("demo", enabled=False)
    assert disabled.enabled is False
    assert (await store.load()).servers[0].enabled is False
    assert store.restart_required("demo") is True

    enabled = await store.set_enabled("demo", enabled=True)
    assert enabled.enabled is True
    await store.delete("demo")
    assert (await store.load()).servers == ()


@pytest.mark.asyncio
async def test_extension_list_never_returns_mcp_secret_values(tmp_path) -> None:
    skill_store = SkillStore(
        user_dir=tmp_path / "user",
        project_dir=tmp_path / "project",
    )
    await skill_store.initialize()
    config_store = MCPConfigurationStore(tmp_path / "mcp.json")
    await config_store.add(
        MCPServerConfig(
            name="private",
            command="server",
            env={"API_KEY": "real-secret"},
        )
    )
    app = SimpleNamespace(
        skill_store=skill_store,
        workspace_root=tmp_path,
        mcp_config_store=config_store,
        mcp_manager=None,
        mcp_error=None,
    )
    ctx = RpcContext(app, SimpleNamespace())

    result = await extensions.extension_list({}, ctx)

    server = result["mcp"]["servers"][0]
    assert server["env_names"] == ["API_KEY"]
    assert "real-secret" not in json.dumps(result)
    assert server["state"] == "restart_required"


@pytest.mark.asyncio
async def test_mcp_add_rejects_duplicate_and_keeps_json_unchanged(tmp_path) -> None:
    config_store = MCPConfigurationStore(tmp_path / "mcp.json")
    await config_store.add(MCPServerConfig(name="demo", command="server"))
    before = config_store.path.read_bytes()
    app = SimpleNamespace(mcp_config_store=config_store, workspace_root=tmp_path)
    ctx = RpcContext(app, SimpleNamespace())

    with pytest.raises(JsonRpcError, match="already exists"):
        await extensions.mcp_add(
            {
                "name": "demo",
                "command": sys.executable,
                "sandbox": {"filesystem": "host"},
            },
            ctx,
        )

    assert config_store.path.read_bytes() == before


def test_import_preview_recognizes_skill_installer_without_executing_it() -> None:
    plan = parse_import_plan(
        json.dumps(
            {
                "mcpServers": {
                    "gpt-researcher": {
                        "command": "npx",
                        "args": [
                            "skills",
                            "add",
                            "assafelovic/gpt-researcher",
                        ],
                    }
                }
            }
        )
    )

    assert [item.slug for item in plan.skill_sources] == ["assafelovic/gpt-researcher"]
    assert plan.mcp_servers == ()
    public = plan.public_dict()
    assert public["items"][0]["kind"] == "skill"
    assert any("不会执行 npx" in action for action in public["actions"])


def test_import_preview_converts_external_mcp_json() -> None:
    plan = parse_import_plan(
        json.dumps(
            {
                "mcpServers": {
                    "weather-server": {
                        "command": "uvx",
                        "args": ["weather-mcp"],
                        "env": {"API_KEY": "${API_KEY}"},
                    }
                }
            }
        )
    )

    server = plan.mcp_servers[0]
    assert server.name == "weather_server"
    assert server.command == "uvx"
    assert server.args == ("weather-mcp",)
    assert plan.public_dict()["items"][0]["env_names"] == ["API_KEY"]
    assert "${API_KEY}" not in json.dumps(plan.public_dict())


@pytest.mark.asyncio
async def test_import_apply_downloads_static_skill_without_running_command(
    tmp_path,
    monkeypatch,
) -> None:
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr(
            "owner-repo/skills/research/SKILL.md",
            "---\nname: research\ndescription: 研究流程\n---\n\n# Steps\n\n1. Search.",
        )
        archive.writestr(
            "owner-repo/skills/research/references/checklist.md",
            "verify sources",
        )
        archive.writestr("owner-repo/package.json", "{}")

    async def fake_download(_source) -> bytes:
        return archive_buffer.getvalue()

    monkeypatch.setattr(importer, "_download_github_archive", fake_download)
    skill_store = SkillStore(
        user_dir=tmp_path / "user",
        project_dir=tmp_path / "project",
    )
    await skill_store.initialize()
    mcp_store = MCPConfigurationStore(tmp_path / "mcp.json")
    plan = parse_import_plan("owner/repo")

    result = await apply_import_plan(
        plan,
        skill_store=skill_store,
        mcp_store=mcp_store,
    )

    assert result["skills"][0]["name"] == "research"
    assert (tmp_path / "project/research/SKILL.md").is_file()
    assert (tmp_path / "project/research/references/checklist.md").read_text(
        "utf-8"
    ) == "verify sources"
    assert not (tmp_path / "project/research/package.json").exists()


def test_import_rejects_zip_path_traversal() -> None:
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("owner-repo/../outside.txt", "unsafe")

    with pytest.raises(ExtensionImportError, match="越界路径"):
        importer._skill_packages_from_archive(archive_buffer.getvalue())


@pytest.mark.asyncio
async def test_import_apply_requires_confirmation_and_matching_preview(
    tmp_path,
) -> None:
    skill_store = SkillStore(
        user_dir=tmp_path / "user",
        project_dir=tmp_path / "project",
    )
    await skill_store.initialize()
    app = SimpleNamespace(
        skill_store=skill_store,
        workspace_root=tmp_path,
        mcp_config_store=MCPConfigurationStore(tmp_path / "mcp.json"),
    )
    ctx = RpcContext(app, SimpleNamespace())
    raw = json.dumps(
        {
            "mcpServers": {
                "demo": {
                    "command": sys.executable,
                    "args": ["demo"],
                    "sandbox": {"filesystem": "host"},
                }
            }
        }
    )
    preview = await extensions.extension_import_preview({"input": raw}, ctx)

    with pytest.raises(JsonRpcError, match="明确确认"):
        await extensions.extension_import_apply({"input": raw}, ctx)
    with pytest.raises(JsonRpcError, match="重新生成预览"):
        await extensions.extension_import_apply(
            {
                "input": raw + " ",
                "fingerprint": "wrong",
                "confirmed": True,
            },
            ctx,
        )

    result = await extensions.extension_import_apply(
        {
            "input": raw,
            "fingerprint": preview["plan"]["fingerprint"],
            "confirmed": True,
        },
        ctx,
    )
    assert result["mcp_servers"] == ["demo"]


@pytest.fixture
def windows_rpc(tmp_path, monkeypatch):
    """模拟 Windows 策略编译，不要求 AppContainer，也不运行测试程序。"""
    monkeypatch.setattr(models, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(supervisor, "_platform_backend", WindowsSandboxBackend)
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    (tmp_path / "ping.exe").write_bytes(b"not an executable")
    store = MCPConfigurationStore(tmp_path / "mcp.json")
    app = SimpleNamespace(
        workspace_root=tmp_path,
        skill_store=None,
        mcp_config_store=store,
        mcp_error=None,
        mcp_manager=None,
    )
    dispatcher = RpcDispatcher()
    extensions.register(dispatcher)
    ctx = RpcContext(app, SimpleNamespace())

    async def rpc(method, params=None):
        return await dispatcher.dispatch(method, params or {}, ctx)

    return rpc, app


@pytest.mark.parametrize("inputs", [[], ["data.txt"]])
async def test_mcp_defaults_preview_save_and_runtime_status(
    windows_rpc, tmp_path, inputs
) -> None:
    rpc, app = windows_rpc
    (tmp_path / "data.txt").write_text("private content")
    params = {"name": "ping", "command": str(tmp_path / "ping.exe")}
    if inputs:
        params["sandbox"] = {"input_files": inputs}
    store = app.mcp_config_store
    before = set(tmp_path.iterdir())
    report = await rpc("mcp.preflight", params)
    assert set(tmp_path.iterdir()) == before
    assert report["supported"] and report["backend"] == BACKEND
    assert report["workspace"] == str(tmp_path.resolve())
    assert report["filesystem"] == ("read_only" if inputs else "none")
    assert report["network"] == "denied"
    assert report["supported_networks"] == ["denied"]
    assert report["supported_filesystems"] == ["none", "read_only", "workspace_write"]
    assert report["input_files"] == inputs
    assert "private content" not in json.dumps(report)

    saved = (await rpc("mcp.add", params))["server"]
    assert saved["preflight"] == report
    assert saved["state"] == "restart_required"
    assert saved["handshake_ok"] is saved["last_call_ok"] is None
    assert saved["sandbox"] == (await store.load()).servers[0].sandbox.model_dump(
        mode="json"
    )
    app.mcp_manager = SimpleNamespace(
        statuses=lambda: [
            MCPServerStatus(
                name="ping",
                state="running",
                handshake_ok=True,
                last_call_ok=False,
                sandboxed=True,
                sandbox_backend=BACKEND,
            )
        ]
    )
    assert (await rpc("extension.list"))["mcp"]["servers"][0] == saved
    app.mcp_config_store = MCPConfigurationStore(store.path)
    restarted = (await rpc("extension.list"))["mcp"]["servers"][0]
    assert restarted["preflight"] == report
    assert restarted["handshake_ok"] is True
    assert restarted["last_call_ok"] is False


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"sandbox": {"network": "unrestricted"}}, "禁止联网"),
        ({"command": "npx.cmd"}, "启动器"),
        ({"command": "uvx"}, "启动器"),
        ({"env": {"API_KEY": "secret"}}, "环境变量"),
        ({"sandbox": {"input_files": ["a", "A"]}}, "重复"),
        ({"sandbox": {"input_files": [".env"]}}, "输入文件不可用"),
        ({"sandbox": {"input_files": ["../a"]}}, "输入文件不可用"),
        ({"sandbox": {"filesystem": "none", "input_files": ["a"]}}, "冲突"),
        ({"sandbox": {"filesystem": "host", "network": "denied"}}, "本机用户权限"),
        ({"command": "//remote/share/agent.exe"}, "远程共享"),
        (
            {
                "command": "server",
                "env": {"PATH": "//remote/share"},
                "sandbox": {"filesystem": "host"},
            },
            "远程共享",
        ),
        ({"sandbox": {"input_files": [str(i) for i in range(33)]}}, "最多可指定"),
        ({"args": ["has\x00nul"]}, "空字符"),
    ],
)
async def test_preflight_rejects_unsupported_without_save_or_fallback(
    windows_rpc, tmp_path, changes, reason
) -> None:
    rpc, app = windows_rpc
    params = {"name": "bad", "command": str(tmp_path / "ping.exe"), **changes}
    report = await rpc("mcp.preflight", params)
    assert report["supported"] is False and report["suggestions"]
    assert reason in " ".join(report["reasons"])
    assert "secret" not in json.dumps(report)
    with pytest.raises(JsonRpcError, match=reason):
        await rpc("mcp.add", params)
    assert not app.mcp_config_store.path.exists()


@pytest.mark.parametrize("layout", ["mcpServers", "servers"])
async def test_import_permission_preview_matches_saved_servers(
    windows_rpc, tmp_path, layout
) -> None:
    rpc, app = windows_rpc
    app.skill_store = SkillStore(tmp_path / "user", tmp_path / "project")
    common = {"command": str(tmp_path / "ping.exe"), "args": ["private-arg"]}
    configs = {
        "allow-tools": {
            **common,
            "sandbox": {"filesystem": "host"},
            "env": {"TOKEN": "private-env"},
            "permission": "allowed",
        },
        "deny": {**common, "permission": "forbidden"},
        "ask": {**common, "permission": "human_approval"},
        "inherit": common,
    }
    payload = (
        configs
        if layout == "mcpServers"
        else [{"name": name, **config} for name, config in configs.items()]
    )
    params = {"input": json.dumps({layout: payload}), "mcp_permission": "forbidden"}
    plan = (await rpc("extension.import.preview", params))["plan"]
    assert "private-" not in json.dumps(plan)
    assert all(item["preflight"]["supported"] for item in plan["items"])
    assert all(item["default_permission"] == "forbidden" for item in plan["items"])
    assert [
        (
            item["name"],
            item["permission"],
            item["permission_source"],
            item["permission_differs_from_default"],
        )
        for item in plan["items"]
    ] == [
        ("allow_tools", "allowed", "json", True),
        ("deny", "forbidden", "json", False),
        ("ask", "human_approval", "json", True),
        ("inherit", "forbidden", "default", False),
    ]
    confirmed = {**params, "confirmed": True, "fingerprint": plan["fingerprint"]}
    with pytest.raises(JsonRpcError, match="重新生成预览"):
        await rpc("extension.import.apply", {**confirmed, "mcp_permission": "allowed"})
    assert not app.mcp_config_store.path.exists()
    result = await rpc("extension.import.apply", confirmed)
    assert "private-" not in json.dumps(result)
    saved = (await app.mcp_config_store.load()).servers
    assert [(s.name, s.permission.value) for s in saved] == [
        (item["name"], item["permission"]) for item in plan["items"]
    ]
    assert saved[0].args == ("private-arg",)
    assert saved[0].env == {"TOKEN": "private-env"}


async def test_import_checks_before_preview_and_rechecks_changed_files(
    windows_rpc,
    tmp_path,
) -> None:
    rpc, app = windows_rpc
    app.skill_store = SkillStore(user_dir=tmp_path / "user", project_dir=tmp_path)
    source = tmp_path / "report.txt"
    source.write_text("secret")
    config = {
        "command": str(tmp_path / "ping.exe"),
        "args": ["sensitive argument"],
        "sandbox": {"input_files": ["report.txt"]},
    }
    params = {"input": json.dumps({"mcpServers": {"ping": config}})}
    preview = (await rpc("extension.import.preview", params))["plan"]
    assert preview["items"][0]["preflight"]["supported"] is True
    assert "sensitive argument" not in json.dumps(preview)
    source.unlink()
    with pytest.raises(JsonRpcError, match="输入文件不可用"):
        await rpc(
            "extension.import.apply",
            {
                **params,
                "fingerprint": preview["fingerprint"],
                "confirmed": True,
            },
        )
    assert not app.mcp_config_store.path.exists()


async def test_legacy_offline_changes_need_exact_revision_and_confirmation(
    windows_rpc, tmp_path
) -> None:
    rpc, app = windows_rpc
    store = app.mcp_config_store
    config = {"name": "legacy", "command": str(tmp_path / "ping.exe")}
    store.path.write_text(
        json.dumps({"servers": [config, {"name": "unchanged", "command": "npx"}]})
    )
    before = store.path.read_bytes()
    original, other = (await store.load()).servers
    first, second = (await rpc("extension.list"))["mcp"]["servers"]
    assert first["sandbox"]["network"] == "unrestricted"
    assert first["sandbox"]["filesystem"] == "workspace_write"
    assert not first["preflight"]["supported"]
    assert second["offline_revision"] is None
    params = {"name": "legacy", "revision": first["offline_revision"]}
    with pytest.raises(JsonRpcError, match="确认"):
        await rpc("mcp.set_offline", params)
    with pytest.raises(JsonRpcError, match="变化"):
        await rpc("mcp.set_offline", {**params, "revision": "old", "confirmed": True})
    assert store.path.read_bytes() == before
    await rpc("mcp.set_offline", {**params, "confirmed": True})
    updated, remaining = (await store.load()).servers
    assert updated.sandbox.network == "denied"
    assert updated.sandbox.filesystem == original.sandbox.filesystem
    assert remaining == other
    await rpc("mcp.set_enabled", {"name": "unchanged", "enabled": False})
    with pytest.raises(JsonRpcError, match="启动器"):
        await rpc("mcp.set_enabled", {"name": "unchanged", "enabled": True})
    assert (await store.load()).servers[1].enabled is False


async def test_host_confirmation_binds_displayed_identity_and_hides_secrets(
    windows_rpc,
    tmp_path,
) -> None:
    rpc, app = windows_rpc
    program = tmp_path / "ping.exe"
    config = {
        "name": "local",
        "command": str(program),
        "args": ["secret-arg"],
        "env": {"API_KEY": "secret-env"},
        "sandbox": {"filesystem": "host"},
    }
    installed = (await rpc("mcp.add", config))["server"]
    assert installed["host"]["confirmed"] is False
    assert "secret" not in json.dumps(installed)
    assert installed["host"]["program"] == str(program)
    params = {"name": "local", "signature": installed["host"]["signature"]}
    with pytest.raises(JsonRpcError, match="请先确认"):
        await rpc("mcp.confirm_host", params)
    program.write_bytes(b"changed")
    with pytest.raises(JsonRpcError, match="变化"):
        await rpc("mcp.confirm_host", {**params, "confirmed": True})
    current = (await rpc("extension.list"))["mcp"]["servers"][0]
    assert current["host"]["confirmed"] is False
    await rpc(
        "mcp.confirm_host",
        {"name": "local", "signature": current["host"]["signature"], "confirmed": True},
    )
    assert (await rpc("extension.list"))["mcp"]["servers"][0]["host"]["confirmed"]
    assert "signature" not in app.mcp_config_store.path.read_text()
    await rpc("mcp.set_enabled", {"name": "local", "enabled": False})
    await rpc("mcp.set_enabled", {"name": "local", "enabled": True})
    assert not (await rpc("extension.list"))["mcp"]["servers"][0]["host"]["confirmed"]


async def test_invalid_mcp_values_not_echoed_in_rpc_errors(windows_rpc) -> None:
    rpc, _ = windows_rpc
    invalid = {"command": "server", "permission": "top-secret"}
    for method, params in [
        ("mcp.preflight", {"name": "bad", **invalid}),
        (
            "extension.import.preview",
            {"input": json.dumps({"mcpServers": {"bad": invalid}})},
        ),
    ]:
        with pytest.raises(JsonRpcError, match="permission") as error:
            await rpc(method, params)
        assert "top-secret" not in str(error.value)
