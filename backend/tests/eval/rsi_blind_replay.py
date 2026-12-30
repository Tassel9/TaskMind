"""Verify all no-table proposals, screenings, selected policies and execution rows."""

import argparse
import asyncio
import json
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from app.harness.rsi.versions import fingerprint

from .rsi_batch import load
from .rsi_blind_data import BLOCKS, H1, conflict_tasks, dev_tasks, tasks
from .rsi_blind_final import lock, verdict
from .rsi_blind_proposals import BLOCK_ORDER, run
from .rsi_blind_select import checkout, decide, dry_tasks, key, options, screen
from .rsi_replay import Records, _check_delivery, require, same
from .rsi_search import FLAGS
from .rsi_trial import MODEL


def costs(rows):
    totals = {k: sum(r[k] for r in rows) for k in ("calls", "hit", "miss", "out")}
    return dict(
        runs=len(rows),
        **totals,
        CNY=(totals["hit"] * 2 + totals["miss"] * 100 + totals["out"] * 400) / 1e8,
    )


def read_final(folder, dataset, arms, records):
    need = {
        f"{arm}-{c.case_id}-{i}.json": (arm, c, i)
        for arm in arms
        for c in dataset
        for i in range(1, 4 if c.split == "holdout" else 2)
    }
    same(sorted(need), sorted(p.name for p in folder.glob("*.json")), "final slots")
    rows = []
    for file, (arm, c, rep) in need.items():
        row = load(folder / file)
        fixed = dict(
            arm=arm,
            case_id=c.case_id,
            spec_hash=c.spec_hash,
            split=c.split,
            count=c.count,
            repeat=rep,
            family=c.family,
            domain=c.domain,
            model=MODEL,
            **arms[arm],
        )
        same({k: row[k] for k in fixed}, fixed, file)
        records.usage(row)
        _check_delivery(row, c, file)
        rows.append(row)
    return sorted(rows, key=lambda r: (r["case_id"], r["arm"], r["repeat"]))


def account(rows):
    executions = [r for r in rows if "case_id" in r]
    flags = Counter(k for r in executions for k in FLAGS if r[k])
    return dict(
        **costs(rows),
        task_runs=len(executions),
        flags={k: flags[k] for k in FLAGS},
        checksum=fingerprint(rows),
    )


async def replay(folder, *, selection_only=False):
    tracker = Records()
    spec = load(folder / "task_manifest.json")
    dev = tracker.batch(
        folder / "development",
        [c for b in BLOCKS for c in dev_tasks(b)],
        {"h1": spec["prior"]["h1"]},
    )
    with redirect_stdout(StringIO()):
        proposals = await run(folder, False)
    require(len(proposals) == 2 * len(BLOCK_ORDER), "Incomplete proposals")
    for row in proposals:
        tracker.usage(row)
        require(row["tools"] <= 2 and row["calls"] <= 3, "proposal overrun")
        require(all(r["out"] <= 1800 for r in row["receipts"]), "output cap")
        same(
            row["actual_prompts"],
            [fingerprint(spec["protocol"]["instructions"])] * row["calls"],
            "actual model instructions",
        )
    arms = options(folder, proposals)
    same(
        checkout(folder, proposals, arms),
        load(folder / "selection_lock.json"),
        "selection lock",
    )
    dry = tracker.batch(folder / "screen", dry_tasks(), arms, dry=True)
    passed = screen(dry, arms, proposals)
    same(passed, load(folder / "screening.json"), "dry-run screening")
    paired = tracker.batch(
        folder / "paired", tasks("selection", "boundary"), passed["eligible"]
    )
    decision = decide(folder, proposals, passed, paired)
    same(decision, load(folder / "decision.json"), "selected policies")
    same(decision["arms"], load(folder / "frozen_arms.json"), "frozen arms")
    same(spec["prior"]["h1"]["policy"], H1.model_dump(), "H1")
    groups = {"development": dev, "proposals": proposals, "selection": paired}
    review = None
    if not selection_only:
        saved = load(folder / "sealed_review.json")
        frozen = lock(folder)
        same(frozen, load(folder / "runlock.json"), "final lock")
        final = read_final(
            folder / "final", tasks("holdout", "guards"), frozen["arms"], tracker
        )
        probes = read_final(
            folder / "conflict", conflict_tasks(), frozen["arms"], tracker
        )
        review = verdict(frozen["arms"], final, probes)
        same(review, saved, "sealed review")
        groups.update(
            main=[r for r in final if r["arm"] != "prior2"],
            reference=[r for r in final if r["arm"] == "prior2"],
            conflicts=probes,
        )
    live = [row for group in groups.values() for row in group]
    require(len(tracker.receipts) == sum(r["calls"] for r in live), "receipt coverage")
    return {
        "verified": True,
        "selection_only": selection_only,
        "sections": {k: account(v) for k, v in groups.items()},
        "total": account(live),
        "scripted": tracker.scripted,
        "proposals": {
            r["block"] + "-" + r["tag"]: dict(
                seen=len(set().union(*r["visible"])),
                hits=r["hits"],
                tools=r["tools"],
                offered=[key(x) for x in r["offered"]],
                chosen=decision["blocks"][r["block"]][r["tag"]]["chosen"],
                invalid=r["rejected"],
            )
            for r in proposals
        },
        "sealed_review": review,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--selection-only", action="store_true")
    args = parser.parse_args()
    print(
        json.dumps(
            asyncio.run(replay(args.folder, selection_only=args.selection_only)),
            indent=2,
            ensure_ascii=False,
        )
    )
