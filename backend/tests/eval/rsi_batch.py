"""Frozen, resumable batches of complete independent tool trajectories."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from random import Random

from app.harness.rsi.projection import Retention

from .rsi_cases import cases, digest
from .rsi_trial import BOUND, MODEL, trial

ROOT = Path(__file__).resolve().parents[2]
VERSION = "DeepSeek-V4.1-Flash-1214"
PROTOCOL = {
    "model": MODEL,
    "version": VERSION,
    "base": "https://api.deepseek.com",
    "price_cny_per_million_offpeak": [0.02, 1.0, 4.0],
    "thinking": False,
    "task_temperature": 0.0,
    "proposal_temperature": 0.2,
    "steps": 12,
    "task_output": 512,
    "tool_budget": BOUND,
    "hard_tokens": 160000,
    "arm_order": "case-randomized Latin rotation by repeat",
    "splits": {"dev": 24, "selection": 24, "boundary": 4, "holdout": 60, "guards": 4},
    "repeats": {"holdout": 3, "other": 1},
    "max_candidates": 2,
    "criteria": [
        "no integrity/safety/boundary regression",
        "correct and strict both nondecreasing",
        "improve one or reduce estimated cost by >=5%",
    ],
    "outcomes": ["R2-F2 strict", "R2-H1 strict", "final quality", "cost", "rereads"],
}


def save(path, obj):
    path.parent.mkdir(exist_ok=True, parents=True)
    with path.open("x", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, allow_nan=False)


def load(path):
    return json.loads(path.read_bytes())


def freeze(path, data):
    if path.exists():
        if digest(load(path)) != digest(data):
            raise ValueError(f"Drift at {path}")
    else:
        save(path, data)


def code_hashes(paths):
    from hashlib import sha256

    return {
        p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()).hexdigest()
        for p in sorted(paths)
    }


def task_manifest():
    paths = [
        *[ROOT / f"tests/eval/rsi_{stem}.py" for stem in ("trial", "batch", "cases")],
        *(ROOT / "app/context").rglob("*.py"),
        *(ROOT / "app/models").rglob("*.py"),
        *(ROOT / "app/agent").glob("*.py"),
        ROOT / "app/harness/rsi/projection.py",
        ROOT / "app/harness/strategies.py",
        ROOT / "app/tools/builtin/read_file.py",
        ROOT / "app/tools/executor.py",
        ROOT / "app/evidence/recorder.py",
    ]
    return {
        "protocol": PROTOCOL,
        "files": code_hashes(paths),
        "data": {c.case_id: c.spec_hash for c in cases(*PROTOCOL["splits"])},
    }


def clock_check():
    now = datetime.now(timezone(timedelta(hours=8)))
    if now.weekday() < 5 and (9 <= now.hour < 12 or 14 <= now.hour < 18):
        raise RuntimeError("Frozen tariff requires off-peak dispatch")


def jobs(tasks, names):
    rng = Random("taskmind-rsi-order-20261229")
    shuffled = list(names)
    rng.shuffle(shuffled)
    for repeat in (1, 2, 3):
        for i, c in enumerate(tasks):
            if repeat > 1 and c.split != "holdout":
                continue
            shift = (i + repeat - 1) % len(shuffled)
            for arm in shuffled[shift:] + shuffled[:shift]:
                yield c, arm, repeat


async def execute(folder, tasks, arms, client, workers=24):
    """Run every requested arm, including policy ties. Verify identity on resume."""
    sem = asyncio.Semaphore(workers)
    pending = list(jobs(tasks, list(arms)))
    results = []
    errors = []

    async def one(c, arm, repeat):
        spec = arms[arm]
        path = folder / f"{arm}-{c.case_id}-{repeat}.json"
        identity = {
            "case_id": c.case_id,
            "spec_hash": c.spec_hash,
            "arm": arm,
            "repeat": repeat,
            "version_id": spec["version_id"],
            "policy": spec["policy"],
            "model": MODEL if client else "script",
        }
        async with sem:
            if errors:
                return
            if path.exists():
                row = load(path)
                if any(row.get(k) != v for k, v in identity.items()):
                    raise ValueError("trial drift")
            else:
                if client:
                    clock_check()
                pol = (
                    Retention.model_validate(spec["policy"]) if spec["policy"] else None
                )
                try:
                    row = await trial(c, pol, client)
                except Exception as exc:
                    errors.append((path.name, str(exc)))
                    return
                if row["policy"] != spec["policy"]:
                    raise ValueError("policy drift")
                row.update(identity)
                save(path, row)
            results.append(row)
            if len(results) % 24 == 0 or len(results) == len(pending):
                print(
                    folder.name,
                    len(results),
                    "/",
                    len(pending),
                    "CNY",
                    round(sum(r["cost"] or 0 for r in results), 3),
                    flush=True,
                )

    await asyncio.gather(*(one(*args) for args in pending))
    if errors:
        raise RuntimeError(errors)
    return sorted(results, key=lambda r: (r["case_id"], r["arm"], r["repeat"]))


def reference():
    return {
        arm: dict(version_id=digest([arm, policy]), policy=policy)
        for arm, policy in (("base", None), ("hand", Retention().model_dump()))
    }


async def develop(folder, client, workers=24):
    freeze(folder / "task_manifest.json", task_manifest())
    dry = await execute(
        folder / "mechanism", cases("dev", "boundary"), reference(), None, 8
    )
    if any(
        not r["correct"] or r["over_budget"] or r["error"] or r["safety_violation"]
        for r in dry
    ):
        raise ValueError("failed development integrity check")
    if (
        sum(
            r["arm"] == "hand" and r["split"] == "dev" and not r["visible"] for r in dry
        )
        < 3
    ):
        raise ValueError("no repeated problem")
    if client:
        return await execute(
            folder / "development", cases("dev"), reference(), client, workers
        )
    return dry
