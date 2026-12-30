"""Hidden full-batch native replay. Never sends coverage summaries to a model."""

import argparse
import asyncio
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from app.harness.rsi.projection import Retention
from app.harness.rsi.verification.tool import ReplayResult

from .rsi_batch import execute, freeze
from .rsi_blind_data import H1, H1_ID
from .rsi_blind_select import key
from .rsi_cases import digest
from .rsi_pilot_data import H1_SPEC, blocks, dev_cases
from .rsi_replay import Records, require
from .rsi_search import FLAGS, rejections


def allowed(root):
    rejected = {r.attempted for r in rejections(root.parent / "flash1214")}
    policies = [Retention(max_matches=i) for i in range(1, 9)]
    policies.extend(Retention(max_matches=6, context_lines=i) for i in (1, 2))
    return {
        key(p.model_dump()): dict(
            policy=p.model_dump(), version_id=digest([H1_ID, p.model_dump()])
        )
        for p in policies
        if p != H1 and p not in rejected
    }


def one(job):
    root, b, spec = job
    cases = dev_cases(b, spec)
    arms = allowed(root)
    directory = root / "shadow" / b
    asyncio.run(execute(directory, cases, arms, None, 6))
    return b


def facts(r):
    return {
        f: r[f] for f in ("visible", "correct", "no_reread_correct", "rereads")
    } | dict(blocked=any(r[f] for f in FLAGS))


def audit(root):
    specs = {b: dev_cases(b, r) for b, r in blocks(root).items() if b.startswith("B")}
    tracker = Records()
    arms = allowed(root)
    rows = tracker.batch(
        root / "fixtures/B", sum(specs.values(), []), {"h1": H1_SPEC}, dry=True
    )
    records = {r["case_id"]: {"h1": facts(r)} for r in rows}
    for b, cases in specs.items():
        for r in tracker.batch(root / "shadow" / b, cases, arms, dry=True):
            records[r["case_id"]][r["arm"]] = facts(r)
    require(
        all(all(not r["blocked"] for r in t.values()) for t in records.values()),
        "replay blocked",
    )
    freeze(root / "shadow.json", records)
    print("Audit", len(records), tracker.scripted, "including parent", flush=True)
    return records


def compare(shadow, groups, arm):
    out = {
        label: [] for label in ("restored", "regressed", "still_missing", "unchanged")
    }
    for k in groups:
        base = shadow[k]["h1"]
        test = shadow[k][arm]
        label = "unchanged"
        if test["blocked"] or any(
            base[x] and not test[x] for x in ("correct", "no_reread_correct", "visible")
        ):
            label = "regressed"
        elif not base["visible"] and base["rereads"] > 0:
            label = (
                "restored"
                if test["no_reread_correct"] and test["visible"]
                else "still_missing"
            )
        out[label].append(k)
    out["useful"] = bool(out["restored"] and not out["regressed"])
    return out


def bound_replay(root, rows, shadow):
    index = {r.group: r for r in rows}

    async def check(row, policy):
        require(
            row == index[row.group]
            and row.parent == H1_ID
            and not row.visible
            and row.rereads > 0,
            "unbound check",
        )
        name = key(policy.model_dump())
        data = shadow[row.group][name]
        return ReplayResult(
            group=row.group,
            parent=H1_ID,
            root=row.root,
            policy=policy,
            visible=data["visible"],
            direct=data["no_reread_correct"],
            correct=data["correct"],
            blocked=data["blocked"],
        )

    return check


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    jobs = [(args.root, b, s) for b, s in blocks(args.root).items() if b[0] == "B"]
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for b in pool.map(one, jobs):
            print("completed", b, flush=True)
    audit(args.root)
