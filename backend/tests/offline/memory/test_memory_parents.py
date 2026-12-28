"""Drive the multi-parent evaluation through the real runtime with local replies."""

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.memory.fusion import FusionMemory
from app.memory.ledger import FactLedger
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings, ProviderConfig
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle, Message, MessageRole, ModelResponse, ModelUsage
from tests.eval.memory_parents import run_parents


class _OfflineAdapter(ModelAdapter):
    def __init__(self):
        super().__init__(
            ProviderConfig(
                provider="deepseek",
                model="deepseek-flash",
                api_key=SecretStr("offline"),
                api_style=ApiStyle.CHAT_COMPLETIONS,
            )
        )
        self.requests = []
        self.acknowledgements = 0
        self.concurrent = asyncio.Event()
        self.closed = False

    async def complete(self, request):
        self.requests.append(request)
        text = request.messages[-1].content
        if text.startswith("{"):
            source = json.loads(text)["text"]
            if "无效" in source:
                content = "invalid"
            else:
                content = json.dumps(
                    [
                        {
                            "topic": "结算",
                            "key": "对账周期",
                            "value": "每月一次" if "每月一次" in source else "每周一次",
                            "quote": source,
                        }
                    ],
                    ensure_ascii=False,
                )
        else:
            # Verify overlapping acknowledgements independent of machine speed.
            self.acknowledgements += 1
            if self.acknowledgements >= 2:
                self.concurrent.set()
            await asyncio.wait_for(self.concurrent.wait(), timeout=5)
            content = "已收到"
        return ModelResponse(
            id="offline",
            provider=self.provider,
            model=self.default_model,
            usage=ModelUsage(total_tokens=7),
            message=Message(role=MessageRole.ASSISTANT, content=content),
            finish_reason="stop",
        )

    async def close(self):
        self.closed = True


@pytest.fixture
def offline():
    adapter = _OfflineAdapter()
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    registry.register(
        "deepseek", lambda _: adapter, config=adapter.config, replace=True
    )
    return registry, adapter


async def test_parent_runs_share_evidence_and_drain_jobs(tmp_path: Path, offline):
    registry, adapter = offline
    sources = {
        "a": "项目决定结算对账周期为每周一次。",
        "b": "结算对账规则为每周一次。",
        "c": "谢谢",
    }
    data = await run_parents(tmp_path, registry, sources)
    assert adapter.acknowledgements == len(sources)
    assert len(adapter.requests) == 5
    assert all(
        r.temperature == 0 and r.model == "deepseek-flash" and not r.tools
        for r in adapter.requests
    )
    assert not adapter.closed
    assert json.loads(json.dumps(data)) == data
    assert data["conflicts"] == []
    assert "每周一次" in data["context"]
    assert len(data["records"]) == 1
    assert set(data["records"][0]["sources"]) == {
        data["run_ids"]["a"],
        data["run_ids"]["b"],
    }
    assert len(set(data["run_ids"].values())) == 3
    ledger = FactLedger(tmp_path / "memory", str(tmp_path.resolve()))
    with ledger.transaction() as db:
        batches = {r[0] for r in db.execute("SELECT id FROM batch")}
    assert batches == {data["run_ids"]["a"], data["run_ids"]["b"]}
    for name, run in data["runs"].items():
        assert run["steps"] == 1
        assert run["tool_calls"] == 0
        assert run["answer"] == "已收到"
        reflection = run["reflection"]
        if name == "c":
            assert reflection["reflection_skip_reason"] == "gate:smalltalk"
        else:
            assert reflection["type"] == "memory_reflection_completed"
            assert reflection["usage"]["total_tokens"] == 7


async def test_parent_failure_is_observable_without_suppressing_peer(
    tmp_path: Path, offline
):
    registry, _ = offline
    data = await run_parents(
        tmp_path,
        registry,
        {"bad": "项目决定无效。", "good": "结算对账规则为每周一次。"},
    )
    bad = data["runs"]["bad"]["reflection"]
    assert bad["type"] == "memory_reflection_failed"
    assert bad["reflection_error"]
    assert data["records"][0]["sources"] == [data["run_ids"]["good"]]


async def test_late_parent_cannot_overwrite_a_peer_that_already_finished(
    tmp_path: Path, offline, monkeypatch: pytest.MonkeyPatch
):
    registry, adapter = offline
    committed = asyncio.Event()
    complete = adapter.complete
    learn = FusionMemory.learn
    slow = "项目决定结算对账周期为每月一次。"
    snapshots = {}

    async def delayed_reply(request):
        answer = await complete(request)
        if request.messages[-1].content == slow:
            await asyncio.wait_for(committed.wait(), timeout=5)
        return answer

    async def observe_commit(self, run_id, text, **kwargs):
        snapshots[text] = (kwargs["snapshot"], committed.is_set())
        result = await learn(self, run_id, text, **kwargs)
        if text != slow:
            committed.set()
        return result

    monkeypatch.setattr(adapter, "complete", delayed_reply)
    monkeypatch.setattr(FusionMemory, "learn", observe_commit)
    data = await run_parents(
        tmp_path,
        registry,
        {
            "fast": "项目决定结算对账周期为每周一次。",
            "slow": slow,
        },
    )
    assert snapshots[slow] == ((), True)
    assert all(r["answer"] == "已收到" for r in data["runs"].values())
    assert data["records"] == []
    assert data["conflicts"] == [["结算", "对账周期"]]
    assert "待确认" in data["context"]
