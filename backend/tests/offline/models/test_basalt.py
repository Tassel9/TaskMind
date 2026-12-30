from types import SimpleNamespace

import httpx
import pytest

from app.context.capabilities import ModelCapabilityRegistry
from app.models.basalt import LOCAL_QWEN, discover_basalt
from app.models.config import ModelSettings
from app.models.registry import ModelAdapterRegistry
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
