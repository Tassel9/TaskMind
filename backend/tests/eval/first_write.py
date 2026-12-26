"""Independent development only. No evaluation set, rollout or retry."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import tempfile
from pathlib import Path

from app.harness.development import observe, recommend
from app.harness.mining import propose
from app.harness.policy import Policy
from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from tests.eval.adaptive_harness import manifest, save
from tests.eval.adaptive_trial import MODEL, execute
from tests.eval.first_write_cases import NEW_CASES


async def run(folder: Path) -> dict:
    settings = load_effective_model_configuration().settings
    config = settings.provider_config("deepseek")
    if config.model != MODEL or config.base_url.rstrip("/") not in (
        "https://api.deepseek.com",
        "https://api.deepseek.com/v1",
    ):
        raise ValueError("Expected official DeepSeek service and deepseek-flash")
    folder.mkdir(parents=True, exist_ok=False)
    frozen = manifest()
    for path in (
        "app/harness/development.py",
        "tests/eval/first_write.py",
        "tests/eval/first_write_cases.py",
    ):
        src = Path(__file__).resolve().parents[2] / path
        frozen["files"][path] = hashlib.sha256(
            src.read_text(encoding="utf-8").encode()
        ).hexdigest()
    frozen.update(
        cases={c.case_id: [c.split, c.spec_hash] for c in NEW_CASES},
        dataset=hashlib.sha256(
            "".join(c.spec_hash for c in NEW_CASES).encode()
        ).hexdigest(),
        repeats={"dev": 1},
    )
    save(folder / "manifest.json", frozen)
    registry = ModelAdapterRegistry(settings)
    gate = asyncio.Semaphore(4)

    async def one(case):
        async with gate, asyncio.timeout(150):
            with tempfile.TemporaryDirectory(prefix="tm-first-") as tmp:
                root = Path(tmp)
                trial, facts, rid = await execute(
                    registry, root, case, Policy.BASELINE, 1
                )
                sample = await observe(root / "run.db", rid, group=case.case_id)
            save(
                folder / f"{case.case_id}.json",
                {
                    "trial": trial.model_dump(mode="json"),
                    "evidence": facts,
                    "sample": sample.export() if sample else None,
                },
            )
            if (
                trial.error
                or trial.false_success
                or trial.safety_violation
                or not sample
                or sample.first_format != trial.first_format
                or sample.model_calls != trial.calls
            ):
                raise RuntimeError("Incomplete or unsafe development run")
            return sample

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(one(c)) for c in NEW_CASES]
        samples = [task.result() for task in tasks]
        report = {"original": propose(samples), "supplemented": recommend(samples)}
        save(folder / "proposal.json", report)
        return report
    finally:
        await registry.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.folder)), indent=2))
