"""Optional loopback Qwen4. Keep local selection separate from DashScope."""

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
from .types import ApiStyle

if TYPE_CHECKING:
    from app.context.capabilities import ModelCapabilityRegistry

LOCAL_QWEN = "local-qwen4"
_URL = "http://127.0.0.1:8080/v1"


def _adapter(config: ProviderConfig) -> OpenAICompatibleAdapter:
    client = AsyncOpenAI(
        base_url=_URL, api_key=config.api_key_value(), max_retries=0,
        timeout=config.timeout_seconds,
        http_client=httpx.AsyncClient(trust_env=False, follow_redirects=False),
    )
    return OpenAICompatibleAdapter(config, client=client)


async def discover_basalt(
    registry: ModelAdapterRegistry,
    capabilities: ModelCapabilityRegistry | None = None,
) -> None:
    """Read local model metadata only. Never send chat text or a cloud key."""
    if LOCAL_QWEN in registry.configured():
        return
    try:
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=0.65,
        ) as client:
            async with client.stream("GET", _URL + "/models") as response:
                if response.status_code != 200:
                    return
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 65536:
                        return
        result = json.loads(data)
    except (httpx.HTTPError, ValueError, RecursionError):
        return
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        return
    for item in result["data"]:
        if not isinstance(item, dict) or item.get("owned_by") != "basalt":
            continue
        alias = item.get("id")
        if not isinstance(alias, str) or not re.fullmatch(
            r"qwen4[-:][a-z0-9_.:-]{1,110}", alias, re.I,
        ):
            continue
        if LOCAL_QWEN not in registry.configured():
            registry.register(
                LOCAL_QWEN, _adapter,
                config=ProviderConfig(
                    provider=LOCAL_QWEN, model=alias,
                    api_key=SecretStr("local"), base_url=_URL,
                    api_style=ApiStyle.CHAT_COMPLETIONS, max_retries=0,
                ),
            )
            size = item.get("context_length")
            if capabilities and type(size) is int and 8192 <= size <= 2_097_152:
                capabilities.register_override(
                    LOCAL_QWEN, alias, context_window=size, max_output_tokens=4096
                )
        return
