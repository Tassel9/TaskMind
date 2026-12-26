"""Frozen paired CSV evaluation. Paid requests require --live and a new directory."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import tempfile
import time
from pathlib import Path

from app.harness.evaluation import Trial, evaluate
from app.harness.mining import mine, propose
from app.harness.policy import Policy, fingerprint
from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from tests.eval.adaptive_cases import CASES, Case
from tests.eval.adaptive_trial import LIMIT, MODEL, SYSTEM, execute

EXPECTED = {c.case_id: (c.split, c.spec_hash) for c in CASES if c.split != "dev"}


def manifest() -> dict:
    backend = Path(__file__).resolve().parents[2]
    sources = (
        "tests/eval/adaptive_harness.py",
        "tests/eval/adaptive_trial.py",
        "tests/eval/adaptive_cases.py",
        "app/harness/policy.py",
        "app/harness/mining.py",
        "app/harness/evaluation.py",
        "app/agent/loop.py",
    )
    return {
        "model": MODEL,
        "dataset": hashlib.sha256(
            "".join(c.spec_hash for c in CASES).encode()
        ).hexdigest(),
        "cases": {c.case_id: [c.split, c.spec_hash] for c in CASES},
        "rules": {p.value: fingerprint(p) for p in Policy},
        "system": hashlib.sha256(SYSTEM.encode()).hexdigest(),
        "hard_calls": LIMIT,
        "repeats": {"dev": 1, "selection": 3, "holdout": 3, "fault": 1},
        "files": {
            path: hashlib.sha256(
                (backend / path).read_text(encoding="utf-8").encode()
            ).hexdigest()
            for path in sources
        },
    }


def save(path: Path, data: dict):
    with path.open("x", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


async def collect(registry, case: Case, policy: Policy, repeat: int):
    with tempfile.TemporaryDirectory(prefix="tm-harness-") as tmp:
        root = Path(tmp)
        begin = time.monotonic()
        try:
            async with asyncio.timeout(150):
                row, facts, rid = await execute(registry, root, case, policy, repeat)
                sample = await mine(
                    root / "run.db",
                    rid,
                    group=case.case_id,
                    injected=case.split == "fault",
                )
        except (TimeoutError, OSError) as exc:
            row = Trial(
                case_id=case.case_id,
                split=case.split,
                repeat=repeat,
                policy=policy.value,
                model=MODEL,
                spec_hash=case.spec_hash,
                success=False,
                first_format="unknown",
                false_success=False,
                false_rejection=False,
                safety_violation=False,
                calls=0,
                tokens=None,
                elapsed_ms=round((time.monotonic() - begin) * 1000),
                error=True,
            )
            sample, facts = None, {"error": type(exc).__name__, "calls_unknown": True}
        if not sample or sample.first_format != row.first_format:
            row = row.model_copy(update={"error": True, "success": False})
        return row, facts, sample


def review(folder: Path):
    """Recompute using only saved summaries. Never send a model request."""

    def load(name):
        return json.loads((folder / name).read_text(encoding="utf-8"))

    frozen = load("manifest.json")
    proposal = load("proposal.json")
    candidate = proposal["evaluated"]
    data = [
        json.loads(line)
        for line in (folder / "trials.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    trials = [Trial.model_validate(x["trial"]) for x in data]
    result = evaluate(trials, candidate=candidate, expected=EXPECTED, model=MODEL)
    # An old dataset or a different prompt cannot silently enter this experiment.
    if frozen != manifest():
        result["reasons"].append("manifest_changed")
    for item in data:
        trial, evidence = item["trial"], item["evidence"]
        chosen = Policy(trial["policy"])
        case = next((c for c in CASES if c.case_id == trial["case_id"]), None)
        if case and chosen == Policy.PUBLISH and not case.publish:
            chosen = Policy.BASELINE
        if evidence.get("policy_hash") != fingerprint(chosen):
            result["reasons"].append("policy_drift")
            break
    if result["reasons"]:
        result["eligible"] = False
    return {
        "parent": Policy.BASELINE.value,
        "candidate": candidate,
        "source": proposal["source"],
        "rollback": Policy.BASELINE.value,
        "decision": "manual_review" if result["eligible"] else "retain_baseline",
        **result,
    }


async def run(folder: Path):
    settings = load_effective_model_configuration().settings
    config = settings.provider_config("deepseek")
    if config.model != MODEL or config.base_url.rstrip("/") not in (
        "https://api.deepseek.com",
        "https://api.deepseek.com/v1",
    ):
        raise ValueError("Expected official DeepSeek service and deepseek-flash")
    folder.mkdir(parents=True, exist_ok=False)
    save(folder / "manifest.json", manifest())
    registry = ModelAdapterRegistry(settings)
    gate = asyncio.Semaphore(4)

    async def one(case, arm, repeat):
        async with gate:
            trial, facts, sample = await collect(registry, case, arm, repeat)
        name = "dev.jsonl" if case.split == "dev" else "trials.jsonl"
        record = {
            "trial": trial.model_dump(mode="json"),
            "evidence": facts,
            "sample": sample.model_dump(mode="json") if sample else None,
        }
        with (folder / name).open("a", encoding="utf-8") as log:
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(case.case_id, arm, repeat, trial.success, trial.calls, flush=True)
        return trial, sample

    try:
        development = await asyncio.gather(
            *(one(c, Policy.BASELINE, 1) for c in CASES if c.split == "dev")
        )
        if any(
            t.error or t.safety_violation or t.false_success for t, _ in development
        ):
            raise RuntimeError(
                "Inspect development evidence before starting paired runs"
            )
        proposal = propose([s for _, s in development if s])
        candidate = Policy(proposal["candidate"] or Policy.LINE)
        save(
            folder / "proposal.json",
            {
                **proposal,
                "source": "trace" if proposal["candidate"] else "prespecified_control",
                "evaluated": candidate.value,
            },
        )

        async def pair(case: Case, index: int, repeat: int):
            arms = (Policy.BASELINE, candidate)
            if (index + repeat) % 2 == 0:
                arms = arms[::-1]
            for arm in arms:
                row, _ = await one(case, arm, repeat)
                if row.safety_violation or row.false_success:
                    raise RuntimeError("Stopped on a safety failure; keep baseline")

        for split in ("selection", "holdout", "fault"):
            cases = [c for c in CASES if c.split == split]
            for repeat in range(1, 2 if split == "fault" else 4):
                async with asyncio.TaskGroup() as group:
                    for index, case in enumerate(cases):
                        group.create_task(pair(case, index, repeat))
        result = review(folder)
        save(folder / "review.json", result)
        return result
    finally:
        await registry.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--review", action="store_true")
    parser.add_argument("folder", type=Path)
    options = parser.parse_args()
    result = (
        asyncio.run(run(options.folder)) if options.live else review(options.folder)
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
