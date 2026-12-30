"""Fresh delayed-lookup tasks and frozen H1 evidence for the no-table ablation."""

import argparse
import asyncio
from pathlib import Path

from app.harness.rsi.optimizer import Observation, prompt
from app.harness.rsi.projection import Retention
from app.harness.rsi.versions import fingerprint

from .rsi_batch import ROOT, code_hashes, execute, freeze, load, task_manifest
from .rsi_cases import SIZES, cases, generate
from .rsi_replay import _check_delivery, require, same
from .rsi_search import FLAGS, rejections, sources
from .rsi_trial import MODEL, flash

BLOCKS = tuple(f"d{i}" for i in range(8))
PRIMARY = BLOCKS[0]
TAGS = ("f2", "r2")
COHORT = "blind29"
H1_ID = "b45edfab8a5b986d4a6c4354db917e5cec35137b14213e90148b70ac4941051a"
H1 = Retention(max_matches=6)
HAND = Retention()


def tasks(*splits, cohort=COHORT):
    return [
        generate(split, index, cohort=cohort)
        for split in splits
        for index in range(SIZES[split])
    ]


def dev_tasks(block):
    if block == "original":
        return cases("dev")
    require(block in BLOCKS, "Invalid development block")
    return tasks("dev", cohort=f"{COHORT}{block}")


def conflict_tasks():
    return [generate("guards", 2, cohort=f"{COHORT}x{i}") for i in range(12)]


def all_tasks():
    return (
        [c for b in BLOCKS for c in dev_tasks(b)]
        + tasks("selection", "boundary", "holdout", "guards")
        + conflict_tasks()
    )


def criteria(final=False):
    a, b = ("holdout", "guards") if final else ("selection", "boundary")
    return {
        c.case_id: (
            a if c.split == a else "boundary",
            c.spec_hash,
            3 if c.split == "holdout" else 1,
        )
        for c in tasks(a, b)
    }


def setup(folder):
    old = folder.parent / "flash1214"
    previous = load(old / "frozen_arms.json")
    same(previous["h1"], dict(version_id=H1_ID, policy=H1.model_dump()), "parent")
    same(previous["hand"]["policy"], HAND.model_dump(), "hand")
    require(load(old / "sealed_review.json")["reviews"]["h1"]["eligible"], "H1")
    data = all_tasks()
    manifest = task_manifest()
    new = {c.case_id: c.spec_hash for c in data}
    require(len(new) == len(set(new.values())) == 296, "Non-unique fresh tasks")
    historical = load(old / "task_manifest.json")
    require(not (set(new) & set(historical["data"])), "Repeated task")
    require(not (set(new.values()) & set(historical["data"].values())), "Repeated spec")
    feedback = rejections(old)
    query = prompt(H1, [HAND], feedback)
    parent_records = sorted((old / "development_h1").glob("*.json"))
    require(len(parent_records) == 24, "Original development batch incomplete")
    return {
        "protocol": manifest["protocol"]
        | {
            "splits": {
                "dev": 192,
                "selection": 24,
                "boundary": 4,
                "holdout": 60,
                "guards": 4,
                "conflict_probes": 12,
            },
            "primary": PRIMARY,
            "proposal_blocks": [*BLOCKS, "original"],
            "natural": BLOCKS[:4],
            "offset_first": BLOCKS[4:],
            "shared_coverage": False,
            "shared_selection_per_policy": True,
            "primary_arms": ["base", "hand", "h1", "f2", "r2"],
            "instructions": query,
            "feedback": [r.model_dump() for r in feedback],
        },
        "prior": {k: previous[k] for k in ("base", "hand", "h1")},
        "original_rows": fingerprint([load(p) for p in parent_records]),
        "data": new,
        "files": manifest["files"]
        | sources()
        | code_hashes(
            [
                Path(__file__),
                ROOT / "app/harness/preview_v2.py",
                ROOT / "tests/eval/rsi_replay.py",
            ]
        ),
    }


def rows_for(folder, block):
    records = (
        folder.parent / "flash1214" / "development_h1"
        if block == "original"
        else folder / "development"
    )
    result = []
    for c in dev_tasks(block):
        r = load(records / f"h1-{c.case_id}-1.json")
        _check_delivery(r, c, c.case_id)
        require(
            r["version_id"] == H1_ID
            and r["arm"] == "h1"
            and r["split"] == "dev"
            and r["case_id"] == c.case_id
            and r["policy"] == H1.model_dump()
            and r["model"] == MODEL
            and r["spec_hash"] == c.spec_hash
            and not any(r[f] for f in FLAGS)
            and r["gate"] is not None
            and any(i < r["gate"] for i in r["seen_steps"]),
            f"Invalid parent record {c.case_id}",
        )
        result.append(
            Observation(
                group=c.case_id,
                root=r["run_id"],
                parent=H1_ID,
                split="dev",
                count=c.count,
                distance=c.match.count("\n"),
                correct=r["correct"],
                visible=r["visible"],
                hits=r["hits"],
                rereads=r["rereads"],
                steps=tuple(
                    (*cut, t["hit"], t["miss"], t["out"])
                    for cut, t in zip(r["cuts"], r["receipts"], strict=True)
                ),
            )
        )
    if block in BLOCKS[4:]:
        result.sort(key=lambda r: r.distance != 2)
    return result


async def develop(folder: Path, workers: int):
    spec = setup(folder)
    freeze(folder / "task_manifest.json", spec)
    client = flash()
    try:
        await execute(
            folder / "development",
            [c for b in BLOCKS for c in dev_tasks(b)],
            {"h1": spec["prior"]["h1"]},
            client,
            workers,
        )
    finally:
        await client.close()
    for b in [*BLOCKS, "original"]:
        require(len(rows_for(folder, b)) == 24, b)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--live", type=Path, required=True)
    cli.add_argument("--workers", type=int, default=32)
    args = cli.parse_args()
    asyncio.run(develop(args.live, args.workers))
