from types import SimpleNamespace

import httpx
import pytest

from app.context.budget import ContextBudgetPolicy
from app.context.capabilities import ModelCapabilityRegistry
from app.models.basalt import discover_basalt
from app.models.config import ModelSettings
from app.models.registry import ModelAdapterRegistry
from app.models.replay import deepseek_tool_mode
from app.models.types import (
    DEEPSEEK_1214,
    LOCAL_DEEPSEEK,
    LOCAL_QWEN,
    Message,
    ModelRequest,
    ToolDefinition,
)
from app.server.rpc.methods.model_settings import chat_selection, model_settings_options
from app.server.rpc.protocol import JsonRpcError

ALIAS = "qwen4:35b-a3b-q3"


def mock_models(monkeypatch, payload):
    client = httpx.AsyncClient

    def request(req):
        assert str(req.url) == "http://127.0.0.1:8080/v1/models"
        assert "authorization" not in req.headers
        return httpx.Response(200, json=payload)

    def factory(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return client(transport=httpx.MockTransport(request), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


async def test_loopback_has_own_model_key_and_native_effort(monkeypatch):
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    caps = ModelCapabilityRegistry()
    mock_models(monkeypatch, {
        "data": [{"id": ALIAS, "owned_by": "basalt", "context_length": 131072}],
    })
    ctx = SimpleNamespace(
        connection=SimpleNamespace(desktop_session="verified", is_closed=False),
        application=SimpleNamespace(
            provider="deepseek", model="deepseek-flash",
            registry=registry, model_capabilities=caps,
        ),
    )
    options = await model_settings_options({"discover_local": True}, ctx)
    assert options["default"]["provider"] == "deepseek"
    row = next(o for o in options["options"] if o["provider"] == LOCAL_QWEN)
    assert row["model"] == ALIAS
    assert caps.lookup(LOCAL_QWEN, ALIAS).context_window == 131072
    config = registry.configured()[LOCAL_QWEN]
    assert config.base_url == "http://127.0.0.1:8080/v1"
    assert config.api_key_value() == "local"
    for effort in ("off", "low", "medium", "high", "xhigh", "max"):
        assert effort in row["efforts"]
        selected = chat_selection({
            "model": ALIAS, "provider": LOCAL_QWEN, "reasoning_effort": effort,
        }, ctx)
        assert selected.extra_body(config.api_style) == {
            "reasoning_effort": "none" if effort == "off" else effort
        }
    with pytest.raises(JsonRpcError):
        chat_selection({"model": "other", "provider": LOCAL_QWEN}, ctx)


@pytest.mark.parametrize("payload", [
    {}, {"data": "not a list"}, {"data": [{"id": ALIAS, "owned_by": "other"}]},
    {"data": [{"id": "another-model", "owned_by": "basalt"}]},
])
async def test_non_basalt_service_does_not_register(monkeypatch, payload):
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    mock_models(monkeypatch, payload)
    await discover_basalt(registry)
    assert LOCAL_QWEN not in registry.configured()
    assert LOCAL_DEEPSEEK not in registry.configured()


async def test_basalt_refresh_tracks_current_model_and_window(monkeypatch):
    reg = ModelAdapterRegistry(ModelSettings(_env_file=None))
    caps = ModelCapabilityRegistry()
    payload = {"data": [{"id": ALIAS, "owned_by": "basalt", "context_length": 131072}]}
    mock_models(monkeypatch, payload)
    ctx = SimpleNamespace(
        connection=SimpleNamespace(desktop_session="test", is_closed=False),
        application=SimpleNamespace(
            provider="deepseek", model="deepseek-flash",
            registry=reg, model_capabilities=caps,
        ),
    )
    await discover_basalt(reg, caps)
    policy = ContextBudgetPolicy(safety_margin_tokens=4096)
    assert policy.compute(caps.lookup(LOCAL_QWEN, ALIAS)).working_input_budget == 64000
    payload["data"] = [{
        "id": DEEPSEEK_1214, "owned_by": "basalt", "context_length": 524288,
        "status": {"value": "loaded"},
    }]
    opts = await model_settings_options({"discover_local": True}, ctx)
    assert opts["default"] == {"provider": "deepseek", "model": "deepseek-flash"}
    assert LOCAL_QWEN not in reg.configured()
    row = next(x for x in opts["options"] if x["provider"] == LOCAL_DEEPSEEK)
    assert row["model"] == "deepseek-v4.1-flash-1214"
    assert row["efforts"] == ["off", "low", "high", "max"]
    cfg = reg.configured()[LOCAL_DEEPSEEK]
    assert cfg.base_url == "http://127.0.0.1:8080/v1" and cfg.api_key_value() == "local"
    budget = policy.compute(caps.lookup(LOCAL_DEEPSEEK, DEEPSEEK_1214))
    assert budget.context_window == 524288
    assert budget.working_input_budget == budget.input_budget == 516096
    assert budget.compact_ceiling_tokens == budget.hard_trigger_tokens
    raw = {"model": DEEPSEEK_1214, "provider": LOCAL_DEEPSEEK}
    for level in row["efforts"]:
        selected = chat_selection({**raw, "reasoning_effort": level}, ctx)
        extra = selected.extra_body(cfg.api_style)
        assert extra == {"reasoning_effort": "none" if level == "off" else level}
        request = ModelRequest(
            model=DEEPSEEK_1214, extra_body=extra,
            tools=(ToolDefinition(name="lookup"),),
            messages=(Message(role="user", content="demo"),),
        )
        assert deepseek_tool_mode(request, LOCAL_DEEPSEEK) == (level != "off")
        assert not deepseek_tool_mode(request, "openai")
    for arg in ({"model": "other"}, {"reasoning_effort": "medium"}):
        with pytest.raises(JsonRpcError):
            chat_selection({**raw, **arg}, ctx)
    payload["data"][0]["context_length"] = 32768
    await discover_basalt(reg, caps)
    assert caps.lookup(LOCAL_DEEPSEEK, DEEPSEEK_1214).context_window == 32768
    payload["data"] = [{"id": ALIAS, "owned_by": "basalt"}]
    await discover_basalt(reg, caps)
    assert LOCAL_DEEPSEEK not in reg.configured() and LOCAL_QWEN in reg.configured()
    with pytest.raises(JsonRpcError):
        chat_selection(raw, ctx)


@pytest.mark.parametrize("changes", [
    {"owned_by": "other"}, {"id": "deepseek-v4.1-flash-1017"},
    {"id": "deepseek-v4.1-flash-1214-other"}, {"status": {"value": "unloaded"}},
])
async def test_only_loaded_basalt_1214_is_identified(monkeypatch, changes):
    reg = ModelAdapterRegistry(ModelSettings(_env_file=None))
    item = {"id": DEEPSEEK_1214, "owned_by": "basalt", **changes}
    mock_models(monkeypatch, {"data": [item]})
    await discover_basalt(reg)
    assert LOCAL_DEEPSEEK not in reg.configured()
