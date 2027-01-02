"""Desktop selections belong to their turn, not the shared adapter or service."""

import asyncio

import pytest

from app.models.types import ApiStyle
from app.server.rpc.protocol import INVALID_STATE, JsonRpcError, RpcErrorCode
from tests.offline.models.test_model_adapters import provider_config
from tests.offline.server.test_agent_server import (
    RepeatingFakeAdapter,
    _model_response,
    make_app,  # noqa: F401
)
from tests.offline.server.test_conversation_inbox import _Chat, _enqueue

PRO = dict(provider="deepseek", model="deepseek-v4-pro", reasoning_effort="max")
FLASH = dict(provider="deepseek", model="deepseek-flash", reasoning_effort="off")


@pytest.fixture
async def models(make_app, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "0")
    app, host, default = make_app()
    config = provider_config("deepseek", ApiStyle.CHAT_COMPLETIONS, "deepseek-flash")
    selected = RepeatingFakeAdapter(config, _model_response("已切换"))
    host.registry.register("deepseek", lambda _: selected, config=config, replace=True)
    chat = _Chat(app, host)
    async with app.router.lifespan_context(app):
        yield chat, selected, default


async def test_options_and_rejections_are_local_and_do_not_reveal_secrets(models):
    chat, selected, default = models
    cid = (await chat.call("conversation.create"))["conversation"].id
    options = await chat.call(
        "model_settings.options", provider="deepseek", model="abc"
    )
    assert options["default"] == {"provider": "fake", "model": "fake-model"}
    assert options["custom"]["efforts"] == []
    assert {
        row["model"]: row["efforts"]
        for row in options["options"]
        if row["provider"] == "deepseek"
    } == {
        "deepseek-flash": ["off", "low", "high", "max"],
        "deepseek-v4-pro": ["off", "low", "high", "max"],
    }
    assert "test-key" not in str(options) and "base_url" not in str(options)
    for invalid in [
        {**PRO, "extra_body": {"input": "secret"}},
        {**PRO, "provider": "unknown"},
        {**PRO, "model": "   "},
        {**PRO, "reasoning_effort": "medium"},
    ]:
        with pytest.raises(JsonRpcError) as error:
            await chat.call(
                "conversation.send",
                conversation_id=cid,
                content="text",
                model_selection=invalid,
            )
        assert error.value.code == RpcErrorCode.INVALID_PARAMS
        assert "secret" not in str(error.value)
        with pytest.raises(JsonRpcError):
            await chat.inbox(cid, **_enqueue("text", model_selection=invalid))
    chat.ctx.connection.desktop_session = None
    for method, params in [
        ("model_settings.options", {}),
        ("model_settings.activate_local", {"provider": "local-deepseek"}),
        ("conversation.send", dict(conversation_id=cid, content="x")),
        ("run.recover", dict(run_id="x")),
    ]:
        with pytest.raises(JsonRpcError) as error:
            await chat.call(method, **params, model_selection=PRO)
        assert error.value.code == INVALID_STATE
    assert selected.requests == default.requests == []


async def test_streaming_choice_isolated_from_parallel_chat_steer_and_queue(models):
    chat, selected, default = models
    selected.complete = chat.complete
    cid = (await chat.call("conversation.create"))["conversation"].id
    other = (await chat.call("conversation.create"))["conversation"].id
    pending = asyncio.create_task(
        chat.call(
            "conversation.send", conversation_id=cid, content="one", model_selection=PRO
        )
    )
    first, finish = await asyncio.wait_for(chat.requests.get(), 5)
    assert first.model == PRO["model"] and first.extra_body["reasoning_effort"] == "max"
    await chat.call("conversation.send", conversation_id=other, content="parallel")
    assert default.requests[0].model == "fake-model"
    assert not default.requests[0].extra_body
    await chat.inbox(cid, **_enqueue("next", model_selection=FLASH))
    await chat.inbox(cid, **_enqueue("revision", "steer", model_selection=FLASH))
    finish.set_result(_model_response("one"))
    second, finish = await asyncio.wait_for(chat.requests.get(), 5)
    assert (second.model, second.extra_body) == (first.model, first.extra_body)
    finish.set_result(_model_response("two"))
    await asyncio.wait_for(pending, 5)
    queued, finish = await asyncio.wait_for(chat.requests.get(), 5)
    assert queued.model == FLASH["model"]
    assert queued.extra_body == {"thinking": {"type": "disabled"}}
    finish.set_result(_model_response("three"))
    await chat.settled(cid)
    await chat.call("conversation.send", conversation_id=cid, content="reset")
    assert len(default.requests) == 2 and default.requests[-1].model == "fake-model"


async def test_queued_selection_survives_interruption_and_recovery(models):
    chat, selected, default = models
    default.complete = chat.complete
    cid, rid, pending, _ = await chat.start()
    await chat.inbox(cid, **_enqueue("next", model_selection=PRO))
    await chat.call("run.interrupt", run_id=rid)
    await asyncio.wait_for(pending, 5)
    await chat.settled(cid, paused=True)
    stored = await chat.ctx.application.conversation_store.pending_inputs(cid)
    assert stored[0][1].model_selection.model == PRO["model"]
    await chat.call("run.recover", run_id=rid, model_selection=FLASH)
    await chat.settled(cid)
    assert [r.model for r in selected.requests] == [FLASH["model"], PRO["model"]]


async def test_direct_delegation_inherits_the_custom_model(models):
    chat, selected, default = models
    await chat.call("subagent.configure", enabled=True)
    cid = (await chat.call("conversation.create"))["conversation"].id
    await chat.call(
        "conversation.send",
        conversation_id=cid,
        content="请两个助手并行核对两份清单：甲、乙",
        model_selection={"provider": "deepseek", "model": "local/custom"},
    )
    assert not default.requests
    assert len(selected.requests) == 3
    assert all(
        r.model == "local/custom" and not r.extra_body for r in selected.requests
    )
