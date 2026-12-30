"""One sealed comparison, followed by offline checks. Does not publish any policy."""

import argparse
import asyncio
from pathlib import Path

from app.harness.rsi.projection import Retention
from app.harness.rsi.review import evaluate
from app.harness.rsi.versions import VersionStore, fingerprint

from .rsi_batch import code_hashes, execute, freeze, load, reference, task_manifest
from .rsi_cases import cases, expected
from .rsi_search import pair, rejections, sources
from .rsi_trial import MODEL, flash, price


def verify(folder):
    impl = {
        "task": fingerprint(task_manifest()),
        "code": sources(),
        "feedback": [r.model_dump() for r in rejections(folder)],
    }
    if load(folder / "search_manifest.json") != impl or (
        fingerprint(load(folder / "task_manifest.json")) != impl["task"]
    ):
        raise ValueError("source drift")
    store = VersionStore(folder / "lineage.sqlite")
    arms = load(folder / "frozen_arms.json")
    if (
        set(arms) != {"base", "hand", "h1", "f2", "r2"}
        or arms["base"] != reference()["base"]
    ):
        raise ValueError("invalid arms")
    versions = {k: store.get(s["version_id"]) for k, s in arms.items() if k != "base"}
    final_key = fingerprint(expected(True))
    for k, v in versions.items():
        if (
            v.metadata["implementation"] != fingerprint(impl)
            or v.metadata["final_manifest_hash"] != final_key
            or v.policy != arms[k]["policy"]
        ):
            raise ValueError("binding mismatch")
    if (
        versions["hand"].policy != Retention().model_dump()
        or versions["h1"].parent != versions["hand"].version_id
        or store.head("approved").version_id != versions["hand"].version_id
    ):
        raise ValueError("invalid parent or production change")
    for tag, branch in (("f2", "fixed"), ("r2", "experiment")):
        v = versions[tag]
        if v.version_id != store.head(branch).version_id:
            raise ValueError("head drift")
        if v != versions["h1"] and v.parent != versions["h1"].version_id:
            raise ValueError("not a child")
    evidence = [load(folder / "second" / (tag + ".json")) for tag in ["f2", "r2"]]
    if len(
        {(p["source_hash"], p["prompt_hash"], p["parent"]) for p in evidence}
    ) != 1 or [p["proposer_id"] for p in evidence] != [
        versions[x].version_id for x in ("hand", "h1")
    ]:
        raise ValueError("proposer attribution")
    return arms, store


def audit(folder, arms, store):
    tasks = expected(True)
    actual = set()
    rows = []
    runs = set()
    receipts = set()
    for p in (folder / "final").glob("*.json"):
        r = load(p)
        if r.get("split") not in {"holdout", "guards"}:
            continue
        k = (r["arm"], r["case_id"], r["repeat"])
        if (
            k in actual
            or r["run_id"] in runs
            or r["model"] != MODEL
            or any(r[f] != v for f, v in arms[k[0]].items())
            or tasks[k[1]][1] != r["spec_hash"]
        ):
            raise ValueError("identity drift")
        for t in r["receipts"]:
            if t["model"] != MODEL or t["id"] in receipts:
                raise ValueError("receipt drift")
            receipts.add(t["id"])
        if (
            any(
                r[f] != sum(t[f] for t in r["receipts"]) for f in ("hit", "miss", "out")
            )
            or r["cost"] != price(r["hit"], r["miss"], r["out"])
            or r["calls"] != len(r["receipts"])
        ):
            raise ValueError("usage drift")
        rows.append(r)
        actual.add(k)
        runs.add(r["run_id"])
    need = {
        (arm, c, i + 1)
        for arm in arms
        for c, (_, _, n) in tasks.items()
        for i in range(n)
    }
    if actual != need:
        raise ValueError("missing or extra sealed runs")
    rows.sort(key=lambda r: (r["case_id"], r["arm"], r["repeat"]))
    result = {
        "arms": arms,
        "rows": len(rows),
        "requests": len(receipts),
        "sha256": fingerprint(rows),
        "reviews": {},
    }
    history = store.history()
    for tag, base in (("h1", "hand"), ("f2", "h1"), ("r2", "h1")):
        vid = arms[tag]["version_id"]
        parent = arms[base]["version_id"]
        if parent == vid:
            result["reviews"][tag] = {"inherited": True}
            continue
        trials = pair(rows, tag, base)
        review = evaluate(
            trials, parent=parent, candidate=vid, expected=tasks, model=MODEL
        )
        saved = next(
            (
                evt
                for evt in history
                if evt["action"] == "finalize" and evt["version_id"] == vid
            ),
            None,
        )
        if saved:
            if saved["trials_hash"] != fingerprint(
                [r.model_dump() for r in trials]
            ) or any(saved[k] != v for k, v in review.items()):
                raise ValueError("finalization drift")
        elif load(folder / "runlock.json")["arms"] == arms:
            if (
                store.finalize(trials, candidate=vid, expected=tasks, model=MODEL)
                != review
            ):
                raise ValueError("admission mismatch")
        result["reviews"][tag] = review
    freeze(folder / "sealed_review.json", result)
    print(result, flush=True)


async def run(folder, live, workers):
    arms, store = verify(folder)
    lock = {
        "arms": arms,
        "evaluator": code_hashes([Path(__file__)]),
        "selection_hash": fingerprint(
            [load(folder / p / "decision.json") for p in ("first", "second")]
        ),
    }
    if live:
        freeze(folder / "runlock.json", lock)
        client = flash()
        try:
            await execute(
                folder / "final", cases("holdout", "guards"), arms, client, workers
            )
        finally:
            await client.close()
    elif (
        load(folder / "runlock.json") != lock
        or not (folder / "sealed_review.json").is_file()
    ):
        raise ValueError("offline replay requires completed sealed batch")
    audit(folder, arms, store)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--workers", type=int, default=32)
    flags = parser.add_mutually_exclusive_group(required=True)
    flags.add_argument("--live", action="store_true")
    flags.add_argument("--review", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.folder, args.live, args.workers))
