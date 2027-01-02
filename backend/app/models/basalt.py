"""Discover a single loopback Basalt model without using cloud credentials."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import httpx
from openai import AsyncOpenAI
from pydantic import SecretStr

from .config import ProviderConfig
from .providers import OpenAICompatibleAdapter
from .registry import ModelAdapterRegistry
from .types import DEEPSEEK_1214, LOCAL_DEEPSEEK, LOCAL_QWEN, ApiStyle

if TYPE_CHECKING:
    from app.context.capabilities import ModelCapabilityRegistry

LOCAL_PROVIDERS = (LOCAL_QWEN, LOCAL_DEEPSEEK)
_URL = "http://127.0.0.1:8080/v1"


def _adapter(config: ProviderConfig) -> OpenAICompatibleAdapter:
    client = AsyncOpenAI(
        base_url=_URL, api_key=config.api_key_value(), max_retries=0,
        timeout=config.timeout_seconds,
        http_client=httpx.AsyncClient(trust_env=False, follow_redirects=False),
    )
    return OpenAICompatibleAdapter(config, client=client)


async def _probe() -> tuple[str, str, int] | None:
    """Read local model metadata only. Never send chat text or a cloud key."""
    try:
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=0.65,
        ) as client:
            async with client.stream("GET", _URL + "/models") as response:
                if response.status_code != 200:
                    return None
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 65536:
                        return None
        result = json.loads(data)
    except (httpx.HTTPError, ValueError, RecursionError):
        return None
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        return None
    for item in result["data"]:
        if not isinstance(item, dict) or item.get("owned_by") != "basalt":
            continue
        alias = item.get("id")
        status = item.get("status")
        if item.get("asleep") or (
            isinstance(status, dict) and status.get("value") != "loaded"
        ):
            continue
        if alias == DEEPSEEK_1214:
            provider = LOCAL_DEEPSEEK
        elif isinstance(alias, str) and re.fullmatch(
            r"qwen4[-:][a-z0-9_.:-]{1,110}", alias, re.I,
        ):
            provider = LOCAL_QWEN
        else:
            continue
        size = item.get("context_length")
        if type(size) is not int or not 8192 <= size <= 2_097_152:
            size = 32_768
        return provider, alias, size
    return None


async def discover_basalt(
    registry: ModelAdapterRegistry,
    capabilities: ModelCapabilityRegistry | None = None,
    *,
    other_workspaces: tuple[
        tuple[ModelAdapterRegistry, ModelCapabilityRegistry], ...
    ] = (),
) -> None:
    """Share one loopback snapshot across the desktop's warm workspaces."""
    result = await _probe()
    for adapters, caps in ((registry, capabilities), *other_workspaces):
        await _apply_model(adapters, caps, result)


async def _apply_model(
    registry: ModelAdapterRegistry,
    capabilities: ModelCapabilityRegistry | None,
    result: tuple[str, str, int] | None,
) -> None:
    configs = registry.configured()
    for key in LOCAL_PROVIDERS:
        if key in configs and (not result or (key, configs[key].model) != result[:2]):
            await registry.unregister(key)
    if not result:
        return
    provider, alias, size = result
    if provider not in registry.configured():
        registry.register(
            provider, _adapter,
            config=ProviderConfig(
                provider=provider, model=alias,
                api_key=SecretStr("local"), base_url=_URL,
                api_style=ApiStyle.CHAT_COMPLETIONS, max_retries=0,
                timeout_seconds=600 if provider == LOCAL_DEEPSEEK else 120,
            ),
        )
    if capabilities is not None:
        capabilities.register_override(
            provider, alias, context_window=size, max_output_tokens=4096,
            preferred_input_tokens=size if provider == LOCAL_DEEPSEEK else None,
        )
