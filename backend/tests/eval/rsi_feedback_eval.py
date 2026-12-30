"""Frozen common-policy evaluation after the proposal tournament."""

import argparse
import asyncio
from dataclasses import replace
from pathlib import Path

from app.harness.rsi.review import evaluate
from app.harness.rsi.versions import fingerprint

from .rsi_batch import code_hashes, execute, freeze, load
from .rsi_blind_data import H1_ID, tasks
from .rsi_blind_select import key
from .rsi_cases import generate
from .rsi_feedback_search import charges, search
from .rsi_replay import Records, require, same
from .rsi_search import pair
from .rsi_trial import MODEL, flash, price


def datasets():
    # A separate split label selects a single repetition in the common batcher.
    selection = tasks("selection", "boundary", cohort="fb29")
    main = [replace(c, split="fresh") for c in tasks("holdout", cohort="fb29")]
    guards = tasks("guards", cohort="fb29")
    probes = [generate("guards", 2, cohort=f"fb29x{i}") for i in range(12)]
    return {"paired": selection, "final": main + guards, "conflict": probes}


def configuration(folder, data):
    protocol = load(folder / "protocol.json")
    result = load(folder / "search.json")
    arms = {"h1": protocol["prior"]["h1"]}
    source = {c.case_id: c.spec_hash for block in data.values() for c in block}
    require(len(source) == 104 and len(set(source.values())) == 104, "duplicate group")
    for previous in ("flash1214", "no-table"):
        old = load(folder.parent / previous / "task_manifest.json")["data"]
        require(
            not (set(source) & set(old) or set(source.values()) & set(old.values())),
            "repeated task",
        )
    for n in (1, 2):
        policy = dict(max_matches=6, context_lines=n)
        arms[key(policy)] = dict(
            policy=policy,
            version_id=fingerprint(
                [H1_ID, policy, fingerprint(source), fingerprint(protocol)]
            ),
        )
    return dict(
        arms=arms,
        data=source,
        code=code_hashes([Path(__file__)]),
        protocol=fingerprint(protocol),
        proposals=fingerprint(result),
    )


def review(rows, cases, arms, *, final):
    main = "holdout" if final else "selection"
    expected = {
        c.case_id: (
            "boundary" if c.split in ("boundary", "guards") else main,
            c.spec_hash,
            1,
        )
        for c in cases
    }
    return {
        name: evaluate(
            pair(rows, name, "h1"),
            parent=H1_ID,
            candidate=spec["version_id"],
            expected=expected,
            model=MODEL,
        )
        for name, spec in arms.items()
        if name != "h1"
    }


def choose(proposals, reports):
    scores = {}
    for name, report in reports.items():
        if report["eligible"]:
            group = report["groups"]["selection"]["candidate"]
            scores[name] = (
                -group["correct"],
                -group["no_reread_correct"],
                group["cost"],
                name,
            )
    decisions = []
    for r in proposals:
        offered = [key(p) for p in r["offered"]]
        eligible = [n for n in offered if n in scores]
        choice = min(eligible, key=scores.get) if eligible else "h1"
        decisions.append(
            dict(
                block=r["block"],
                tag=r["tag"],
                repetition=r["rep"],
                mode=r["mode"],
                offered=offered,
                chosen=choice,
                parent=H1_ID,
                proposal=fingerprint(r),
            )
        )
    return decisions


async def evaluate_run(folder, live, workers):
    proposals = await search(folder, False)
    data = datasets()
    manifest = configuration(folder, data)
    arms = manifest["arms"]
    tracker = Records()
    ids = charges(proposals)
    client = flash() if live else None

    def check(name, obj):
        if live:
            freeze(folder / name, obj)
        else:
            same(load(folder / name), obj, name)

    async def stage(name):
        if live:
            await execute(folder / name, data[name], arms, client, workers)
        return tracker.batch(folder / name, data[name], arms)

    try:
        check("evaluation.json", manifest)
        paired = await stage("paired")
        reports = review(paired, data["paired"], arms, final=False)
        decisions = choose(proposals, reports)
        selection = dict(
            evaluation=fingerprint(manifest),
            rows=fingerprint(paired),
            reports=reports,
            decisions=decisions,
        )
        check("choices.json", selection)
        final = await stage("final")
        probes = await stage("conflict")
    finally:
        if client:
            await client.close()
    require(not tracker.receipts.intersection(ids), "re-used receipts")
    rows = paired + final + probes
    usage = {
        k: sum(r[k] for r in rows) + sum(v[j] for v in ids.values())
        for j, k in enumerate(("hit", "miss", "out"))
    }
    verdict = dict(
        reviews=review(final, data["final"], arms, final=True),
        decisions=fingerprint(selection),
        final=fingerprint(final),
        conflicts=fingerprint(probes),
        executions=len(rows),
        requests=len(ids) + len(tracker.receipts),
        usage=usage,
        CNY=price(**usage),
    )
    check("sealed_review.json", verdict)
    print(verdict, flush=True)
    return proposals, decisions, paired, final, probes


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    cli.add_argument("--live", action="store_true")
    cli.add_argument("--workers", type=int, default=24)
    args = cli.parse_args()
    asyncio.run(evaluate_run(args.folder, args.live, args.workers))
