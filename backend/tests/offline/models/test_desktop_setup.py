"""A clean desktop can configure mail and models before any inference is possible."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_settings import DotEnvSettingsSource, EnvSettingsSource

from app.application import Application
from app.model_settings import service
from app.models.config import ModelSettings
from app.server.app import create_app
from app.server.rpc import INVALID_STATE, JsonRpcError, RpcContext
from app.server.workspaces import WorkspaceCatalog
from app.skill_learning import SkillLearningSettings
from tests.offline.server.test_agent_server import _require_result, _rpc_call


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


@pytest.mark.parametrize(
    ("provider", "model"),
    [("qwen", "qwen3.7-plus"), ("deepseek", "deepseek-v4-pro")],
)
async def test_clean_desktop_mail_then_configure_and_restart(
    clean_install, tmp_path, provider, model,
):
    async with desktop(clean_install) as rpc:
        view = await rpc("model_settings.get")
        assert not view["restart_required"]
        assert not any(item["configured"] for item in view["providers"])
        deepseek = next(p for p in view["providers"] if p["provider"] == "deepseek")
        assert deepseek["official_host"] == "api.deepseek.com"
        assert deepseek["preset_models"] == ["deepseek-flash", "deepseek-v4-pro"]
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
        next(p for p in rows if p["provider"] == provider).update(
            model=model, api_key="fixture-key",
        )
        saved = await rpc(
            "model_settings.update",
            default_provider=provider,
            providers=rows,
            **{k: view[k] for k in ("summary", "reflection", "maintenance")},
        )
        assert saved["can_restart"] and saved["restart_required"]
        assert saved["active_model"] == "请选择模型"
        assert next(
            p["model"] for p in saved["providers"] if p["provider"] == provider
        ) == model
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
        assert view["active_provider"] == provider
        assert view["active_model"] == model
        choices = await rpc("model_settings.options")
        assert choices["default"] == {"provider": provider, "model": model}
        assert {row["provider"] for row in choices["options"]} == {provider}
        presets = next(
            p["preset_models"] for p in view["providers"] if p["provider"] == provider
        )
        assert {row["model"] for row in choices["options"]} == set(presets)

        # Enabling another provider leaves all active role names unchanged.
        next(p for p in rows if p["provider"] == provider).pop("api_key")
        next(p for p in rows if p["provider"] == "openai")["api_key"] = "fixture"
        await rpc(
            "model_settings.update",
            default_provider=provider,
            providers=rows,
            **{k: view[k] for k in ("summary", "reflection", "maintenance")},
        )
        assert (await rpc("model_settings.get"))["restart_required"]

    async with desktop(clean_install) as rpc:
        assert not (await rpc("model_settings.get"))["restart_required"]
        choices = await rpc("model_settings.options")
        assert {row["provider"] for row in choices["options"]} == {provider, "openai"}


async def test_invalid_credentials_are_not_part_of_rpc_errors(clean_install):
    async with desktop(clean_install) as rpc:
        rows = [
            {k: p[k] for k in ("provider", "model", "base_url", "api_style")}
            for p in (await rpc("model_settings.get"))["providers"]
        ]
        rows[0]["api_key"] = "SYNTHETIC" * 2500
        for method, params in (
            ("model_settings.test", rows[0]),
            ("model_settings.update", dict(default_provider="openai", providers=rows)),
        ):
            with pytest.raises(JsonRpcError) as error:
                await rpc(method, **params)
            assert "SYNTHETIC" not in repr(error.value.to_body())


def test_model_snapshot_and_restart_blockers_follow_the_host(clean_install, tmp_path):
    book = WorkspaceCatalog(
        tmp_path / "state" / "models.db", default=clean_install["workspace_root"]
    )
    models = service.ModelSettingsService(
        base_settings=ModelSettings(
            model_default_provider="deepseek", deepseek_api_key=SecretStr("fixture")
        )
    )

    def build(root):
        return Application(
            model_settings_service=models,
            **{**clean_install, **book.application_kwargs(root)},
        )

    original = build(book.root)
    server = create_app(
        original, workspaces=book, workspace_factory=build,
        restart_callback=lambda: None,
    )
    server.state.desktop_token = "a" * 64
    headers = {"origin": "null", "X-TaskMind-Desktop": "a" * 64}
    with TestClient(server, client=("127.0.0.1", 10032)) as client:
        with client.websocket_connect("/rpc", headers=headers) as ws:
            def call(method, **params):
                return _require_result(_rpc_call(ws, 1, method, params)[0])

            def switch(root):
                root.mkdir(exist_ok=True)
                call("workspace.switch", current=str(book.root), path=str(root))

            assert not call("model_settings.get")["restart_required"]
            switch(tmp_path / "second")
            rows = [
                {k: p[k] for k in ("provider", "model", "base_url", "api_style")}
                for p in call("model_settings.get")["providers"]
            ]
            next(p for p in rows if p["provider"] == "openai")["api_key"] = "fixture"
            call("model_settings.update", default_provider="deepseek", providers=rows)
            switch(book.default)
            assert server.state.application is original
            assert call("model_settings.get")["restart_required"]
            switch(tmp_path / "third")
            assert call("model_settings.get")["restart_required"]
            options = call("model_settings.options")["options"]
            assert {p["provider"] for p in options} == {"deepseek"}
            book.host.requests[original] += 1
            try:
                state = call("model_settings.get")
                assert state["restart_blocked_by_workspace"]
                assert not state["can_restart"]
                assert "error" in _rpc_call(ws, 2, "system.restart")[0]
            finally:
                del book.host.requests[original]
            assert call("model_settings.get")["can_restart"]
