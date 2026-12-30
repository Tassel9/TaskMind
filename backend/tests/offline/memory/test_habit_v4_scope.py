"""Offline model fixture. No model credentials or connections required."""

import json

import pytest

from app.models.config import ProviderConfig
from app.models.types import Message, MessageRole, ModelResponse
from tests.eval import habit_v4_scope as scope


class TestCipher:
    owner = "simulated-scope-owner"

    @staticmethod
    def protect(data, entropy):
        return b"test:" + data

    @staticmethod
    def unprotect(data, entropy):
        return data[5:]


class Offline:
    config = ProviderConfig.model_construct(provider="qwen", model="offline")

    def __init__(self):
        self.requests = []

    async def complete(self, request):
        self.requests.append(request.model)
        first = request.messages[0]
        text = "示例结果"
        if first.name == "taskmind_preference_analysis":
            text = '{"owner":"other","task":"skip","checks":[]}'
        elif first.content and "post-run long-term memory reflector" in first.content:
            text = '{"action":"none"}'
        return ModelResponse(
            id="offline",
            provider="qwen",
            model="offline",
            message=Message(role=MessageRole.ASSISTANT, content=text),
        )


async def test_qualified_branches_are_independent_and_resumable(monkeypatch, tmp_path):
    monkeypatch.setattr(scope.store, "_WindowsDPAPI", TestCipher)
    # Two branches of one pair exercise the real encrypted-ledger interface,
    # conversation path, matcher instrumentation and SQLite restore.
    case = scope.habit_v4_cases.CASES["choice_socks"]
    monkeypatch.setattr(scope.habit_v4_cases, "CASES", {"choice_socks": case})
    out = tmp_path / "scope"
    adapter = Offline()
    original = scope.daily_preferences.MODEL
    result = await scope.study(adapter, out, 2, False, "offline")
    assert scope.daily_preferences.MODEL == original
    assert set(adapter.requests) == {"offline"}
    assert result["histories"] == 2 and result["turns"] == 4
    assert result["measures"]["unchanged"] == 4
    assert result["measures"]["injected"] == result["measures"]["used"] == 0
    assert result["measures"]["entered_match"] > 0
    assert result["measures"]["entered_match"] == result["measures"]["matcher_returned"]
    for p in out.glob("new_*-?.json"):
        g = json.loads(p.read_text(encoding="utf-8"))
        assert len({r["conversation_id"] for r in g["rows"]}) == 2
        assert {r["prompt"] for r in g["rows"]} == set(case.near)
        assert all(r["text"] and r["calls"] and r["diagnostics"] for r in g["rows"])
    adapter.requests.clear()
    assert await scope.study(adapter, out, 1, True, "offline") == result
    assert not adapter.requests
    with pytest.raises(ValueError, match="manifest"):
        await scope.study(adapter, out, 1, True, "different")


def test_policy_filter_call_and_use_are_separate_denominators():
    r = dict(
        eligible=True,
        entered_match=True,
        matcher_returned=True,
        injected=True,
        used=["x"],
        unchanged=False,
        persisted_hint=False,
        ok=True,
        decision={"status": "applied"},
        match_reasons=["selected"],
    )
    blocked = dict(
        r,
        eligible=False,
        entered_match=False,
        matcher_returned=False,
        injected=False,
        used=[],
        unchanged=True,
    )
    skipped = dict(blocked, eligible=True)
    stats = scope.measures([r, blocked, skipped])
    assert stats["n"] == 3 and stats["eligible"] == 2
    assert stats["eligible_without_match"] == 1
    assert stats["entered_match"] == stats["injected_among_matched"] == 1
    assert stats["adopted"] == 1 and stats["unchanged"] == 2
