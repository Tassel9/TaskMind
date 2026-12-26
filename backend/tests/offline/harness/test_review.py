"""Exercise the real experiment driver and disk review without a provider."""

import json
from types import SimpleNamespace

from app.harness.policy import Policy, fingerprint
from tests.eval import adaptive_harness as runner
from tests.offline.harness.test_policy import _registry


async def test_trace_proposal_frozen_before_selection_and_offline_replay(
    tmp_path, monkeypatch
):
    config = SimpleNamespace(model=runner.MODEL, base_url="https://api.deepseek.com")
    settings = SimpleNamespace(provider_config=lambda _: config)
    monkeypatch.setattr(
        runner,
        "load_effective_model_configuration",
        lambda: SimpleNamespace(settings=settings),
    )
    folder = tmp_path / "review"

    class Offline:
        async def close(self):
            pass

    monkeypatch.setattr(runner, "ModelAdapterRegistry", lambda _: Offline())
    collect = runner.collect

    async def simulate(_, case, arm, repeat):
        dev = case.split == "dev"
        if not dev:
            proposal = json.loads((folder / "proposal.json").read_bytes())
            assert (
                proposal["source"] == "trace" and proposal["evaluated"] == Policy.LINE
            )
        wrong = dev or (
            arm == Policy.BASELINE
            and case.split != "fault"
            and case.case_id.endswith("01")
        )
        registry, _ = _registry(case, wrong=wrong, skip=wrong)
        return await collect(registry, case, arm, repeat)

    monkeypatch.setattr(runner, "collect", simulate)
    result = await runner.run(folder)
    assert result["decision"] == "manual_review"
    assert runner.review(folder) == result
    logs = folder / "trials.jsonl"
    original = logs.read_text(encoding="utf-8")
    assert len(original.splitlines()) == 76
    logs.write_text(
        original.replace(fingerprint(Policy.LINE), "changed", 1), encoding="utf-8"
    )
    assert "policy_drift" in runner.review(folder)["reasons"]
    logs.write_text(original, encoding="utf-8")
    (folder / "manifest.json").write_text("{}", encoding="utf-8")
    assert runner.review(folder)["decision"] == "retain_baseline"
