"""Interleave the five frozen arms and a pre-existing two-line reference."""

import argparse
import asyncio
from pathlib import Path

from app.harness.rsi.review import evaluate
from app.harness.rsi.versions import fingerprint

from .rsi_batch import ROOT, code_hashes, execute, freeze, load
from .rsi_blind_data import TAGS, conflict_tasks, criteria, setup, tasks
from .rsi_blind_proposals import order
from .rsi_replay import require, same
from .rsi_search import pair
from .rsi_trial import MODEL, flash


def lock(folder):
    spec = setup(folder)
    same(load(folder / "task_manifest.json"), spec, "execution code or data")
    for name in ("proposal_lock", "selection_lock"):
        code = load(folder / (name + ".json"))["code"]
        same(code, code_hashes([ROOT / p for p in code]), "experiment code")
    proposal_ids = {
        f"{b}-{t}": fingerprint(load(folder / "proposals" / f"{b}-{t}.json"))
        for b, t in order()
    }
    same(proposal_ids, load(folder / "selection_lock.json")["proposals"], "proposals")
    decision = load(folder / "decision.json")
    arms = load(folder / "frozen_arms.json")
    same(arms, decision["arms"], "selection")
    require(list(arms) == spec["protocol"]["primary_arms"], "Invalid main arms")
    old = load(folder.parent / "flash1214" / "frozen_arms.json")
    same(old["r2"]["policy"], {"max_matches": 6, "context_lines": 2}, "reference")
    arms["prior2"] = old["r2"]
    return {
        "arms": arms,
        "task": fingerprint(spec),
        "decision": fingerprint(decision),
        "selection": fingerprint(load(folder / "selection_lock.json")),
        "screening": fingerprint(load(folder / "screening.json")),
        "code": code_hashes([Path(__file__)]),
    }


def verdict(arms, rows, probes):
    reviews = {}
    for tag in TAGS:
        parent, child = (arms[t]["version_id"] for t in ("h1", tag))
        reviews[tag] = (
            {"kept_parent": True}
            if parent == child
            else evaluate(
                pair(rows, tag, "h1"),
                parent=parent,
                candidate=child,
                expected=criteria(True),
                model=MODEL,
            )
        )
    all_rows = rows + probes
    ids = [c["id"] for r in all_rows for c in r["receipts"]]
    require(
        len(rows) == 184 * len(arms) and len(probes) == 12 * len(arms), "batch size"
    )
    require(len(ids) == len(set(ids)) and all(ids), "duplicates")
    return dict(
        reviews=reviews,
        trials=len(rows),
        extra_conflicts=len(probes),
        requests=len(ids),
        data_hash=fingerprint(rows),
        conflict_hash=fingerprint(probes),
    )


async def run(folder, workers):
    locked = lock(folder)
    freeze(folder / "runlock.json", locked)
    client = flash()
    try:
        rows = await execute(
            folder / "final",
            tasks("holdout", "guards"),
            locked["arms"],
            client,
            workers,
        )
        probes = await execute(
            folder / "conflict", conflict_tasks(), locked["arms"], client, workers
        )
    finally:
        await client.close()
    result = verdict(locked["arms"], rows, probes)
    freeze(folder / "sealed_review.json", result)
    print(result, flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--live", type=Path, required=True)
    cli.add_argument("--workers", type=int, default=32)
    args = cli.parse_args()
    asyncio.run(run(args.live, args.workers))
