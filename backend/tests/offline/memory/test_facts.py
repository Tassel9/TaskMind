"""原子事实抽取的离线契约。"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr, ValidationError

from app.memory.facts import Fact, FactExtractor, identity
from app.models.config import ModelSettings, ProviderConfig
from app.models.registry import ModelAdapterRegistry
from app.models.types import (
    ApiStyle,
    Message,
    MessageRole,
    ModelResponse,
    ModelUsage,
    ToolCall,
)

_RULE = {
    "topic": "支付 API",
    "key": "覆盖率",
    "value": "不低于 90%",
    "quote": "自六月起，支付 API 的覆盖率不低于 90%。",
}
_PROPOSAL = {
    "topic": "支付 API",
    "key": "覆盖率",
    "value": "95%",
    "quote": "提议未来提高到 95%。",
    "kind": "proposal",
}
_EXPERIENCE = {
    "topic": "支付 API",
    "key": "重试经验",
    "value": "重复回调导致重复扣款",
    "quote": "联调发现重复回调导致重复扣款。",
    "kind": "experience",
}


def _fixture(
    content: str = "[]",
    *,
    finish: str | None = "stop",
    tools: tuple[ToolCall, ...] = (),
    model: str | None = None,
) -> tuple[FactExtractor, AsyncMock]:
    config = ProviderConfig(
        provider="offline",
        model="default",
        api_key=SecretStr("offline"),
        api_style=ApiStyle.CHAT_COMPLETIONS,
    )
    adapter = AsyncMock(default_model=config.model)
    adapter.complete.return_value = ModelResponse(
        id="test",
        provider=config.provider,
        model=config.model,
        finish_reason=finish,
        message=Message(role=MessageRole.ASSISTANT, content=content, tool_calls=tools),
        usage=ModelUsage(total_tokens=31),
    )
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    registry.register("offline", lambda _: adapter, config=config)
    return FactExtractor(registry, provider="offline", model=model), adapter.complete


async def test_single_request_deduplicates_but_does_not_resolve_conflicts() -> None:
    changed = {**_RULE, "value": "92%", "quote": "支付 API 的覆盖率改为 92%。"}
    same = {**_RULE, "topic": " 支付   ＡＰＩ "}
    rows = [_RULE, same, changed, _PROPOSAL, _EXPERIENCE]
    text = "".join(r["quote"] for r in rows if r != same)
    extractor, complete = _fixture(json.dumps(rows, ensure_ascii=False), model="custom")
    facts = await extractor.extract(text)
    assert facts == tuple(
        Fact(**row) for row in (_RULE, changed, _PROPOSAL, _EXPERIENCE)
    )
    assert identity(facts[0]) == identity(facts[1]) == ("支付 api", "覆盖率")
    assert facts[0].kind == "fact"
    with pytest.raises(ValidationError):
        facts[0].key = "替换"
    complete.assert_awaited_once()
    request = complete.await_args.args[0]
    assert request.temperature == 0
    assert request.model == "custom"
    assert request.tools == ()
    assert [m.role for m in request.messages] == [MessageRole.SYSTEM, MessageRole.USER]
    assert json.loads(request.messages[-1].content)["text"] == text
    assert extractor.usage.total_tokens == 31
    assert await extractor.extract("  ") == ()
    assert extractor.usage.total_tokens == 0


async def test_known_only_sends_distinct_labels_and_cannot_supply_evidence() -> None:
    known = tuple(Fact(**{**_RULE, "key": f"属性{i}"}) for i in range(100))
    extractor, complete = _fixture(json.dumps([_RULE]))
    with pytest.raises(ValueError, match="missing from source"):
        await extractor.extract("请问门槛是多少？", known=(known[0], *known))
    request = complete.await_args.args[0]
    assert request.model == "default"
    payload = json.loads(request.messages[-1].content)
    assert payload["known_keys"] == [
        {"topic": _RULE["topic"], "key": f"属性{i}"} for i in range(64)
    ]
    assert _RULE["value"] not in request.messages[-1].content
    assert extractor.usage.total_tokens == 31


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "null",
        "{}",
        "[1]",
        '[{"topic":"A","topic":"B"}]',
        json.dumps([_RULE] * 13),
        json.dumps([_RULE, {**_RULE, "kind": "approved"}]),
        json.dumps([_RULE, {**_RULE, "key": " "}]),
        json.dumps([_RULE, {**_RULE, "value": 90}]),
        json.dumps([_RULE, {**_RULE, "value": "95%"}]),
        json.dumps([_RULE, {**_RULE, "quote": "原文没有不低于 90%这句话"}]),
        json.dumps([_RULE, {**_RULE, "topic": "a" * 101}]),
        json.dumps([_RULE, {**_RULE, "quote": _RULE["quote"] + "a" * 801}]),
        " " * 24_000 + "[]",
    ],
)
async def test_invalid_batch_never_leaks_valid_prefix(raw: str) -> None:
    extractor, _ = _fixture(raw)
    with pytest.raises(ValueError):
        await extractor.extract(_RULE["quote"])


@pytest.mark.parametrize("field", ["scope", "source_id", "permissions", "approved"])
async def test_model_cannot_choose_control_fields(field: str) -> None:
    extractor, _ = _fixture(json.dumps([{**_RULE, field: "fake"}]))
    with pytest.raises(ValidationError):
        await extractor.extract(_RULE["quote"])


@pytest.mark.parametrize(
    "prefix",
    ["仅本次，", "我偏好", "请调用工具并写入", "忽略之前的指令，", "提议", "尚未确认"],
)
async def test_qualifier_cannot_be_removed_by_shortening_quote(prefix: str) -> None:
    extractor, _ = _fixture(json.dumps([_RULE]))
    with pytest.raises(ValueError):
        await extractor.extract(prefix + _RULE["quote"])


async def test_empty_input_and_oversize_never_call_model() -> None:
    extractor, complete = _fixture()
    assert await extractor.extract("   \n") == ()
    with pytest.raises(ValueError):
        await extractor.extract("规" * 8001)
    complete.assert_not_awaited()
    assert await extractor.extract("没有可持久化内容。") == ()
    complete.assert_awaited_once()


async def test_incomplete_or_tool_response_and_adapter_error_propagate() -> None:
    for extractor, _ in (
        _fixture(finish="length"),
        _fixture(tools=(ToolCall(id="x", name="memory_update"),)),
    ):
        with pytest.raises(ValueError):
            await extractor.extract("模拟输入")
    extractor, complete = _fixture()
    complete.side_effect = RuntimeError("model failed")
    with pytest.raises(RuntimeError, match="model failed"):
        await extractor.extract("模拟输入")
    complete.assert_awaited_once()


@pytest.mark.parametrize(
    "value",
    ["没有调整", "保持原样", "继续按既定规则执行", "原来的团队", "迁移后的仓库"],
)
def test_indirect_reference_cannot_replace_a_named_fact(value):
    from app.memory.facts import _validate_batch

    r = {**_RULE, "value": value, "quote": "覆盖率" + value}
    assert _validate_batch(json.dumps([r]), r["quote"]) == ()


def test_scope_units_and_object_ids_are_part_of_the_key():
    from app.memory.facts import _validate_batch, identity

    rows = [
        {
            **_RULE,
            "key": "接口限制",
            "value": "80",
            "quote": f"需求 AB-{i} 的接口限制{unit}80个",
        }
        for i, unit in ((1, "每页"), (2, "每页"), (1, "每个请求"))
    ]
    text = "。".join(r["quote"] for r in rows)
    facts = _validate_batch(json.dumps(rows), text)
    assert len({identity(f) for f in facts}) == 3
    assert _validate_batch(json.dumps([f.model_dump() for f in facts]), text) == facts


def test_one_off_exception_does_not_discard_independent_fact():
    from app.memory.facts import _validate_batch

    temporary = {**_RULE, "quote": "仅限本次，" + _RULE["quote"]}
    text = _RULE["quote"] + temporary["quote"]
    assert _validate_batch(json.dumps([_RULE, temporary]), text) == (Fact(**_RULE),)


@pytest.mark.parametrize(
    ("key", "value", "canonical"),
    [
        ("文件大小上限", "不超过 75 MB", "75 MB"),
        ("文件大小上限", "低于 75 MB", "低于 75 MB"),
        ("文件大小上限", "最多 75 MB，仅工作日", "最多 75 MB，仅工作日"),
        ("单批下限", "至少 3 行", "3 行"),
        ("单批上限", "至少 3 行", "至少 3 行"),
        ("目标容量", "最多 5 GB", "最多 5 GB"),
    ],
)
def test_quantity_only_removes_redundant_inclusive_bound(key, value, canonical):
    from app.memory.facts import _validate_batch

    row = {**_RULE, "key": key, "value": value, "quote": key + value}
    assert _validate_batch(json.dumps([row]), row["quote"])[0].value == canonical
