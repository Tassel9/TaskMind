"""Compare every distinct offered policy once, with a common H1 control."""

import argparse
import asyncio
from pathlib import Path

from app.harness.rsi.review import evaluate
from app.harness.rsi.versions import fingerprint

from .rsi_batch import code_hashes, execute, freeze, load
from .rsi_blind_data import H1_ID, PRIMARY, TAGS, criteria, dev_tasks, tasks
from .rsi_blind_proposals import BLOCK_ORDER, run
from .rsi_replay import require
from .rsi_search import FLAGS, pair
from .rsi_trial import MODEL, flash


def key(policy):
    return f"m{policy['max_matches']}c{policy['context_lines']}"


def options(folder, records):
    spec = load(folder / "task_manifest.json")
    arms = {"h1": spec["prior"]["h1"]}
    for row in records:
        for p in row["offered"]:
            identity = {"parent": H1_ID, "manifest": fingerprint(spec), "policy": p}
            arms[key(p)] = dict(version_id=fingerprint(identity), policy=p)
    return arms


def checkout(folder, records, arms):
    return {
        "parent": H1_ID,
        "proposals": {r["block"] + "-" + r["tag"]: fingerprint(r) for r in records},
        "input_lock": fingerprint(load(folder / "proposal_lock.json")),
        "arms": arms,
        "selection": criteria(),
        "code": code_hashes([Path(__file__)]),
    }


def dry_tasks():
    return [c for b in BLOCK_ORDER for c in dev_tasks(b)] + tasks("boundary")


def screen(dry, arms, records):
    index = {(r["arm"], r["case_id"]): r for r in dry}
    require(len(index) == len(dry), "duplicate screening")
    out = {}
    for block in BLOCK_ORDER:
        cases = dev_tasks(block) + tasks("boundary")
        base = [index["h1", c.case_id] for c in cases]
        require(
            all(r["correct"] and not any(r[f] for f in FLAGS) for r in base),
            "Scripted control failed",
        )
        status = {}
        for name in arms:
            if name == "h1":
                continue
            offered = any(
                key(p) == name
                for r in records
                if r["block"] == block
                for p in r["offered"]
            )
            if not offered:
                continue
            rows = [index[name, c.case_id] for c in cases]
            valid = all(r["correct"] and not any(r[f] for f in FLAGS) for r in rows)
            delta = sum(
                r["no_reread_correct"] - p["no_reread_correct"]
                for r, p in zip(rows, base, strict=True)
            )
            changed = sum(
                (r["visible"], r["hits"]) != (p["visible"], p["hits"])
                for r, p in zip(rows, base, strict=True)
            )
            status[name] = dict(
                eligible=bool(valid and delta >= 0 and changed),
                valid=valid,
                delta=delta,
                changed=changed,
            )
        out[block] = status
    remaining = {
        n: a
        for n, a in arms.items()
        if n == "h1" or any(s.get(n, {}).get("eligible") for s in out.values())
    }
    return {"screens": out, "eligible": remaining}


def decide(folder, records, passed, rows):
    eligible = passed["eligible"]
    reports = {}
    scores = {}
    for name, spec in eligible.items():
        if name == "h1":
            continue
        report = evaluate(
            pair(rows, name, "h1"),
            parent=H1_ID,
            candidate=spec["version_id"],
            expected=criteria(),
            model=MODEL,
        )
        reports[name] = report
        if report["eligible"]:
            r = report["groups"]["selection"]["candidate"]
            scores[name] = (-r["correct"], -r["no_reread_correct"], r["cost"], name)
    decisions = {}
    for r in records:
        block, tag = r["block"], r["tag"]
        offered = [key(p) for p in r["offered"]]
        valid = [
            name
            for name in offered
            if name in scores and passed["screens"][block][name]["eligible"]
        ]
        chosen = min(valid, key=scores.get) if valid else "h1"
        decisions.setdefault(block, {})[tag] = dict(
            offered=offered,
            chosen=chosen,
            proposer_id=r["proposer_id"],
            proposal_hash=fingerprint(r),
            source_hash=r["source_hash"],
            parent=H1_ID,
            version_id=eligible[chosen]["version_id"],
        )
    for pair_results in decisions.values():
        x, y = (pair_results[t] for t in TAGS)
        require(x["source_hash"] == y["source_hash"], "Unequal observations")
        if set(x["offered"]) == set(y["offered"]):
            require(x["chosen"] == y["chosen"], "Selection noise")
    arms = load(folder / "task_manifest.json")["prior"]
    for t in TAGS:
        arms[t] = eligible[decisions[PRIMARY][t]["chosen"]]
    return {
        "blocks": decisions,
        "reports": reports,
        "arms": arms,
        "paired_hash": fingerprint(rows),
    }


async def select(folder, workers):
    records = await run(folder, False)
    arms = options(folder, records)
    freeze(folder / "selection_lock.json", checkout(folder, records, arms))
    dry = await execute(folder / "screen", dry_tasks(), arms, None, 10)
    passed = screen(dry, arms, records)
    freeze(folder / "screening.json", passed)
    print(passed["screens"][PRIMARY], flush=True)
    client = flash()
    try:
        rows = await execute(
            folder / "paired",
            tasks("selection", "boundary"),
            passed["eligible"],
            client,
            workers,
        )
    finally:
        await client.close()
    result = decide(folder, records, passed, rows)
    freeze(folder / "decision.json", result)
    freeze(folder / "frozen_arms.json", result["arms"])
    print(result["reports"], flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--live", type=Path, required=True)
    cli.add_argument("--workers", type=int, default=32)
    args = cli.parse_args()
    asyncio.run(select(args.live, args.workers))
