"""A clean desktop can configure mail and models before any inference is possible."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_settings import DotEnvSettingsSource, EnvSettingsSource

from app.application import Application
from app.model_settings import service
from app.server.app import create_app
from app.server.rpc import INVALID_STATE, JsonRpcError, RpcContext
from app.skill_learning import SkillLearningSettings


@pytest.fixture
def clean_install(tmp_path, monkeypatch):
    # Do not read a developer's .env, model credentials or sandbox sessions.
    monkeypatch.setattr(EnvSettingsSource, "_load_env_vars", lambda self: {})
    monkeypatch.setattr(DotEnvSettingsSource, "_load_env_vars", lambda self: {})
    monkeypatch.setattr("app.sandbox.windows.recover_orphaned_sessions", lambda: None)
    monkeypatch.setenv("TASKMIND_DESKTOP_MANAGED", "1")
    monkeypatch.delenv("TASKMIND_FUSION_MEMORY", raising=False)
    monkeypatch.setattr(
        "app.models.registry.ModelAdapterRegistry.get",
        lambda *_: pytest.fail("unexpected model access"),
    )
    store = service.ModelSettingsStore(tmp_path / "settings" / "models.json")
    vault = {}
    secrets = SimpleNamespace(get=vault.get, set=vault.__setitem__)
    monkeypatch.setattr(service, "ModelSettingsStore", lambda: store)
    monkeypatch.setattr(service, "WindowsCredentialSecretStore", lambda: secrets)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return dict(
        workspace_root=workspace,
        database=tmp_path / "taskmind.db",
        memory_dir=tmp_path / "memory",
        tasks_dir=tmp_path / "tasks",
        skills_user_dir=tmp_path / "user-skills",
        skills_project_dir=tmp_path / "project-skills",
        mcp_config=tmp_path / "mcp.json",
        skill_learning_settings=SkillLearningSettings(
            skill_learning_data_dir=tmp_path / "learning"
        ),
    )


@asynccontextmanager
async def desktop(config):
    app = Application(**config)
    app.connectors.qqmail = SimpleNamespace(
        unavailable_reason=None,
        needs_setup=True,
        authorize=AsyncMock(return_value="fixture@qq.com"),
        recent=AsyncMock(return_value=[]),
        disconnect=AsyncMock(),
    )
    host = create_app(app, restart_callback=lambda: None)
    ctx = RpcContext(
        app,
        SimpleNamespace(
            desktop_session="test",
            is_closed=False,
            connector_requests=set(),
        ),
    )

    async def rpc(method, **params):
        return await host.state.dispatcher.dispatch(method, params, ctx)

    async with host.router.lifespan_context(host):
        yield rpc


@pytest.mark.parametrize("mode", ["source", "1"])
async def test_multiple_environment_keys_without_usable_default(
    clean_install, monkeypatch, mode,
):
    monkeypatch.setenv("TASKMIND_DESKTOP_MANAGED", mode)
    monkeypatch.setattr(
        EnvSettingsSource, "_load_env_vars",
        lambda self: {"qwen_api_key": "sample-a", "deepseek_api_key": "sample-b"},
    )
    assert Application(provider="qwen", **clean_install).provider == "qwen"
    async with desktop(clean_install) as rpc:
        view = await rpc("model_settings.get")
        assert not view["restart_required"]
        assert not view["active_roles"]["main"]["enabled"]
        assert view["active_model"] == "请选择模型"
        choices = await rpc("model_settings.options")
        assert {row["provider"] for row in choices["options"]} == {"qwen", "deepseek"}
        rows = [
            {k: p[k] for k in ("provider", "model", "base_url", "api_style")}
            for p in view["providers"]
        ]
        saved = await rpc(
            "model_settings.update", default_provider="deepseek", providers=rows,
            **{k: view[k] for k in ("summary", "reflection", "maintenance")},
        )
        assert saved["restart_required"]
    async with desktop(clean_install) as rpc:
        view = await rpc("model_settings.get")
        assert view["active_provider"] == "deepseek"
        assert view["active_roles"]["main"]["enabled"]
        assert not view["restart_required"]


def test_unmanaged_and_explicit_model_still_require_configuration(
    clean_install,
    monkeypatch,
):
    with pytest.raises(ValueError, match="is not configured"):
        Application(provider="openai", **clean_install)
    monkeypatch.delenv("TASKMIND_DESKTOP_MANAGED")
    with pytest.raises(ValueError, match="No model provider"):
        Application(**clean_install)


async def test_clean_desktop_mail_then_configure_and_restart(clean_install, tmp_path):
    async with desktop(clean_install) as rpc:
        view = await rpc("model_settings.get")
        assert not view["restart_required"]
        assert not any(item["configured"] for item in view["providers"])
        assert not any(role["enabled"] for role in view["active_roles"].values())
        choices = await rpc("model_settings.options")
        assert choices["options"] == []
        assert choices["default"]["model"] == "请选择模型"
        with pytest.raises(JsonRpcError, match="设置") as error:
            await rpc("conversation.send", conversation_id="new", content="test")
        assert error.value.code == INVALID_STATE

        accounts = await rpc("connections.list")
        assert any(item["id"] == "qqmail" for item in accounts["providers"])
        bound = await rpc(
            "connections.bindQQ",
            confirmed=True,
            account="fixture@qq.com",
            code="syntheticcodetest",
        )
        assert await rpc("resources.recent", confirmed=True, **bound) == {
            "candidates": []
        }
        await rpc("connections.disconnect", confirmed=True, **bound)

        # Match the editable fields submitted by ModelSettingsPanel.
        rows = [
            {k: p[k] for k in ("provider", "model", "base_url", "api_style")}
            for p in view["providers"]
        ]
        next(p for p in rows if p["provider"] == "qwen")["api_key"] = "fixture-key"
        saved = await rpc(
            "model_settings.update",
            default_provider="qwen",
            providers=rows,
            **{k: view[k] for k in ("summary", "reflection", "maintenance")},
        )
        assert saved["can_restart"] and saved["restart_required"]
        assert (await rpc("model_settings.get"))["restart_required"]
        assert (await rpc("model_settings.options"))["options"] == []
        assert "fixture-key" not in repr(saved)
        assert (
            b"fixture-key" not in (tmp_path / "settings" / "models.json").read_bytes()
        )

    async with desktop(clean_install) as rpc:
        view = await rpc("model_settings.get")
        assert not view["restart_required"]
        assert view["active_roles"]["main"]["enabled"]
        assert view["active_provider"] == "qwen"
        choices = await rpc("model_settings.options")
        assert choices["default"]["provider"] == "qwen"
        assert {row["provider"] for row in choices["options"]} == {"qwen"}
