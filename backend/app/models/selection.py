"""Per-turn model selection. Only the host knows endpoints and credentials."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field

from .config import ProviderConfig
from .types import DEEPSEEK_1214, LOCAL_DEEPSEEK, LOCAL_QWEN, ApiStyle

# These are suggestions for official services, not a remote entitlement check.
_PRESETS = {
    "api.deepseek.com": ("deepseek-flash", "deepseek-v4-pro"),
    "api.openai.com": ("gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano"),
    "api.anthropic.com": ("claude-opus-4-6", "claude-sonnet-4-6"),
    "dashscope.aliyuncs.com": ("qwen4-max", "qwen3.7-plus", "qwen3.7-flash"),
}
OFFICIAL_HOSTS = {
    "deepseek": "api.deepseek.com",
    "openai": "api.openai.com",
    "anthropic": "api.anthropic.com",
    "qwen": "dashscope.aliyuncs.com",
}
_DEEPSEEK = ("off", "low", "high", "max")
_LEVELS = ("low", "medium", "high")
_QWEN_BUDGET = {"low": 1024, "medium": 4096, "high": 16384}


def model_presets(provider: str) -> tuple[str, ...]:
    """Official suggestions are available even before a key is configured."""
    return _PRESETS.get(OFFICIAL_HOSTS.get(provider, ""), ())


def model_options(config: ProviderConfig) -> tuple[str, ...]:
    official = OFFICIAL_HOSTS.get(config.provider)
    host = urlparse(config.base_url).hostname if config.base_url else official
    names = model_presets(config.provider) if host == official else ()
    return tuple(dict.fromkeys((config.model, *names)))


class ModelSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    provider: str = Field(min_length=1, max_length=128, pattern=r"^[^\s\p{Cc}]+$")
    model: str = Field(min_length=1, max_length=256, pattern=r"^[^\s\p{Cc}]+$")
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=32)

    def efforts(self, style: ApiStyle) -> tuple[str, ...]:
        """Advertise distinct controls only for recognized model/API pairs."""
        name = self.model.lower()
        if (
            self.provider == LOCAL_DEEPSEEK
            and self.model == DEEPSEEK_1214
            and style == ApiStyle.CHAT_COMPLETIONS
        ):
            return _DEEPSEEK
        if self.provider == LOCAL_QWEN and style == ApiStyle.CHAT_COMPLETIONS:
            return ("off", "low", "medium", "high", "xhigh", "max")
        if self.provider == "deepseek" and name in {
            "deepseek-flash",
            "deepseek-v4-pro",
            "deepseek-v4-flash",
        }:
            return _DEEPSEEK
        if self.provider == "openai":
            if re.fullmatch(r"gpt-5\.[245](?:-mini|-nano)?(?:-\d{4}-\d\d-\d\d)?", name):
                return ("off", *_LEVELS, "xhigh")
            if name == "gpt-5.1":
                return ("off", *_LEVELS)
            if name in {"gpt-5", "gpt-5-mini", "gpt-5-nano"}:
                return ("minimal", *_LEVELS)
            if name in {"o1", "o3", "o3-mini", "o4-mini"}:
                return _LEVELS
        if self.provider == "anthropic" and style == ApiStyle.ANTHROPIC_MESSAGES:
            if name == "claude-opus-4-6":
                return ("off", *_LEVELS, "max")
            if name == "claude-sonnet-4-6":
                return ("off", *_LEVELS)
        if self.provider == "qwen" and style == ApiStyle.CHAT_COMPLETIONS:
            if name in {"qwen4-max", "qwen4-35b-a3b"}:
                return ("off", "low", "high", "xhigh")
            if re.fullmatch(r"qwen3\.[567]-(?:plus|max|flash)", name):
                return ("off", *_LEVELS)
        return ()

    def extra_body(self, style: ApiStyle) -> dict[str, Any]:
        """Use each adapter's native wire fields, never forward arbitrary kwargs."""
        effort = self.reasoning_effort
        if not effort:
            return {}
        if effort not in self.efforts(style):
            raise ValueError("Unsupported reasoning effort")
        disabled = effort == "off"
        if style == ApiStyle.RESPONSES:
            return {"reasoning": {"effort": "none" if disabled else effort}}
        if self.provider == "deepseek":
            if disabled:
                return {"thinking": {"type": "disabled"}}
            return {"thinking": {"type": "enabled"}, "reasoning_effort": effort}
        if self.provider == "anthropic":
            if disabled:
                return {"thinking": {"type": "disabled"}}
            return {
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": effort},
            }
        if self.provider == "qwen" and self.model.lower().startswith("qwen3."):
            if disabled:
                return {"enable_thinking": False}
            return {"enable_thinking": True, "thinking_budget": _QWEN_BUDGET[effort]}
        return {"reasoning_effort": "none" if disabled else effort}


_selection: ContextVar[ModelSelection | None] = ContextVar("chat_model", default=None)


@contextmanager
def select_model(value: ModelSelection | None) -> Iterator[None]:
    # Child inferences inherit the foreground turn. Background jobs start with
    # a fresh context and keep the configured service model.
    token = _selection.set(value)
    try:
        yield
    finally:
        _selection.reset(token)


def current_selection() -> ModelSelection | None:
    return _selection.get()
