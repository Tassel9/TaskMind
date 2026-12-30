"""基于 tiktoken 的 token 数量估算。

用于在每次模型调用前估算请求占用的 token 数（消息 + 工具定义），
作为上下文窗口管理的第一步。

精度策略：
- OpenAI 模型：优先使用 tiktoken 对应编码，不加系数。
- 非 OpenAI 模型（Qwen / DeepSeek / Anthropic 等）：tiktoken 没有它们的
  词表，统一用 cl100k_base 近似，并乘以 ``>1`` 的保守系数向上取整，
  避免低估导致上下文溢出。系数可按模型族覆盖。
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from copy import copy
from typing import Any

import tiktoken
from tiktoken import Encoding

from app.models.replay import replay_for
from app.models.types import Message, ToolDefinition

DEFAULT_ENCODING = "cl100k_base"
_MAX_COUNT_ENTRIES = 4096
_MAX_COUNT_CHARS = 2_000_000
_CountKey = tuple[str | None, str | None, str]

# 非 OpenAI 模型的保守系数：这些模型的 BPE 与 cl100k_base 有差异，
# 用 >1 的系数向上取整，避免低估。
#
# 校准依据（scripts/calibrate_tokens.py，本地 Trace 464 个 deepseek 样本，
# 2026-09）：估算/实际比值 P50=1.13、P95=1.31、最差 0.79。旧系数 1.2 的
# 中位数偏高但尾部存在 21% 低估；上调到 1.35 后最差样本约 0.89，剩余
# 缺口由 input_budget 的安全余量与"预算按实际 Usage 累计"兜底。
# 重新校准：.venv/bin/python scripts/calibrate_tokens.py
DEFAULT_FAMILY_FACTORS: dict[str, float] = {
    "openai": 1.0,
    "qwen": 1.2,
    "deepseek": 1.35,
    "anthropic": 1.15,
    "other": 1.25,
}


class TokenEstimator:
    """估算文本、消息序列与工具定义的 token 数量。"""

    def __init__(
        self,
        default_encoding: str = DEFAULT_ENCODING,
        factors: dict[str, float] | None = None,
    ) -> None:
        self._default_encoding = default_encoding
        self._factors = {**DEFAULT_FAMILY_FACTORS, **(factors or {})}
        self._cache: dict[str, Encoding] = {}
        self._counts: dict[_CountKey, int] | None = None
        self._remaining_chars = _MAX_COUNT_CHARS

    def estimate_text(
        self,
        text: str,
        *,
        model: str | None = None,
        provider: str | None = None,
    ) -> int:
        if not text:
            return 0
        counts = self._counts
        key = (provider, model, text)
        if counts is not None and key in counts:
            return counts[key]
        base = len(self._encoding(model).encode(text, disallowed_special=()))
        factor = self.factor_for(provider, model)
        result = base if factor <= 1.0 else math.ceil(base * factor)
        if (
            counts is not None
            and len(counts) < _MAX_COUNT_ENTRIES
            and len(text) <= self._remaining_chars
        ):
            counts[key] = result
            self._remaining_chars -= len(text)
        return result

    def estimate_messages(
        self,
        messages: Sequence[Message],
        *,
        model: str | None = None,
        provider: str | None = None,
    ) -> int:
        total = 0
        for message in messages:
            # 每条消息的角色 / 格式开销
            total += 3
            if replay := replay_for(message, provider, model):
                total += self.estimate_text(replay.text, model=model, provider=provider)
            if message.role is not None:
                total += self.estimate_text(
                    message.role.value,
                    model=model,
                    provider=provider,
                )
            if message.content:
                total += self.estimate_text(
                    message.content,
                    model=model,
                    provider=provider,
                )
            if message.name:
                total += 1 + self.estimate_text(
                    message.name,
                    model=model,
                    provider=provider,
                )
            if message.tool_call_id:
                total += 1 + self.estimate_text(
                    message.tool_call_id,
                    model=model,
                    provider=provider,
                )
            for call in message.tool_calls:
                total += 4  # 工具调用块开销
                total += self.estimate_text(
                    call.name,
                    model=model,
                    provider=provider,
                )
                arguments: Any = call.arguments
                if not isinstance(arguments, str):
                    arguments = json.dumps(
                        arguments,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                total += self.estimate_text(
                    arguments,
                    model=model,
                    provider=provider,
                )
        return total

    def estimate_tools(
        self,
        tools: Sequence[ToolDefinition],
        *,
        model: str | None = None,
        provider: str | None = None,
    ) -> int:
        total = 0
        for tool in tools:
            total += 5  # 工具定义结构开销
            total += self.estimate_text(
                tool.name,
                model=model,
                provider=provider,
            )
            total += self.estimate_text(
                tool.description,
                model=model,
                provider=provider,
            )
            total += self.estimate_text(
                json.dumps(
                    tool.parameters,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                model=model,
                provider=provider,
            )
        return total

    def estimate_request(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolDefinition] = (),
        model: str | None = None,
        provider: str | None = None,
    ) -> int:
        """估算一次完整模型请求（消息 + 工具定义）的 token 数。"""

        return self.estimate_messages(
            messages,
            model=model,
            provider=provider,
        ) + self.estimate_tools(tools, model=model, provider=provider)

    def factor_for(self, provider: str | None, model: str | None) -> float:
        """返回指定模型族适用的保守系数。"""

        family = model_family(provider, model)
        return self._factors.get(family, self._factors["other"])

    def _encoding(self, model: str | None) -> Encoding:
        cache_key = model or self._default_encoding
        if cache_key not in self._cache:
            self._cache[cache_key] = self._encoding_for(model)
        return self._cache[cache_key]

    def _encoding_for(self, model: str | None) -> Encoding:
        if model:
            try:
                return tiktoken.encoding_for_model(model)
            except KeyError:
                pass
        return tiktoken.get_encoding(self._default_encoding)


def request_estimator(estimator: TokenEstimator) -> TokenEstimator:
    """单次上下文准备独享文本计数。自定义估算器保留自身的调用语义。"""

    if type(estimator) is not TokenEstimator:
        return estimator
    # 共享原有编码器和模型系数，用户文本只由局部副本持有。
    local = copy(estimator)
    local._counts = {}
    local._remaining_chars = _MAX_COUNT_CHARS
    return local


def model_family(provider: str | None, model: str | None) -> str:
    """识别模型族（openai / qwen / deepseek / anthropic / other）。

    优先按 provider 判断，其次按模型名判断。
    """

    if provider:
        name = provider.strip().lower()
        if name == "openai":
            return "openai"
        if name == "qwen":
            return "qwen"
        if name == "deepseek":
            return "deepseek"
        if name == "anthropic":
            return "anthropic"
    lowered = (model or "").lower()
    if lowered.startswith(("gpt-", "o1", "o3", "o4")) or "openai" in lowered:
        return "openai"
    if "qwen" in lowered:
        return "qwen"
    if "deepseek" in lowered:
        return "deepseek"
    if "claude" in lowered or "anthropic" in lowered:
        return "anthropic"
    return "other"


_DEFAULT = TokenEstimator()


def default_token_estimator() -> TokenEstimator:
    """返回进程内共享的默认估算器。"""

    return _DEFAULT


__all__ = [
    "DEFAULT_ENCODING",
    "DEFAULT_FAMILY_FACTORS",
    "TokenEstimator",
    "default_token_estimator",
    "model_family",
]
