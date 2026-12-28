"""Deterministic evidence, real local stores, no model or network.

From backend run python -m tests.eval.memory_race --output <path>.
Each round starts from a fresh store. All independent writers open the same
initial state before the barrier. The sibling arm is deliberately one parent
commit for N sources, not N simultaneous SQLite writes.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import platform
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from pathlib import Path

from app.memory.facts import Fact, identity
from app.memory.ledger import FactLedger
from app.memory.manager import MemoryManager

TOPIC = "发布"
SCOPE = "qa"
SEED = {"环境": "联调"}
CASES = ("disjoint", "conflict", "support", "redelivery")
ARMS = ("revision", "ledger", "siblings")


def _proposals(case, n):
    facts = []
    for i in range(n):
        key = f"参数{i}" if case == "disjoint" else "阈值"
        value = f"{80 + i}%" if case in {"disjoint", "conflict"} else "80%"
        source = "event-0" if case == "redelivery" else f"event-{i}"
        quote = f"{source} 确认{TOPIC}{key}为{value}。"
        facts.append((source, Fact(topic=TOPIC, key=key, value=value, quote=quote)))
    return facts


def _parallel(pool, jobs):
    # All inputs, including revision or ticket, were frozen before submission.
    barrier = threading.Barrier(len(jobs), timeout=30)
    futures = [pool.submit(fn, barrier) for fn in jobs]
    return [f.result(timeout=60) for f in futures]


def _millis(start):
    return round((time.perf_counter_ns() - start) / 1e6, 4)


def _manager(root):
    # Disable optional search projection for the write-only baseline.
    return MemoryManager(root, hybrid_search_enabled=False)


async def _seed(root):
    manager = _manager(root)
    await manager.initialize()
    try:
        return await manager.create(
            title=TOPIC,
            summary="当前条件",
            content=json.dumps(SEED, ensure_ascii=False),
        )
    finally:
        await manager.close()


async def _replace(manager, snapshot, patch, barrier=None):
    content = json.dumps(json.loads(snapshot.content) | patch, ensure_ascii=False)
    if barrier:
        barrier.wait()
    start = time.perf_counter_ns()
    try:
        await manager.update_if_revision(
            snapshot.id,
            expected_revision=snapshot.revision,
            title=snapshot.title,
            summary=snapshot.summary,
            content=content,
            reason="并发回放",
        )
    except ValueError as err:
        if "revision conflict" not in str(err):
            raise
        return 0, _millis(start)
    return 1, _millis(start)


def _revision(root, pool, proposals, case):
    initial = asyncio.run(_seed(root))

    def writer(fact):
        def submit(barrier):
            return asyncio.run(
                _replace(_manager(root), initial, {fact.key: fact.value}, barrier)
            )

        return submit

    attempts = _parallel(pool, [writer(f) for _, f in proposals])

    async def inspect():
        manager = _manager(root)
        (first,) = await manager.list()
        state = json.loads(first.content)
        # Simulate a lost acknowledgement. Replay the exact initial requests.
        for _, fact in proposals:
            ok, _ = await _replace(manager, initial, {fact.key: fact.value})
            if ok:
                raise RuntimeError("stale replay accepted")
        (latest,) = await manager.list()
        result = dict(
            state=state,
            visible_conflict=False,  # Markdown has no durable conflict set.
            revision=first.revision,
            replay_stable=first == latest,
            replay_rejected=len(proposals),
        )
        if case == "disjoint":
            # An additional, explicit retry policy. Never retry a conflicting key.
            retries = 0
            for _, fact in proposals:
                if fact.key not in state:
                    ok, _ = await _replace(manager, latest, {fact.key: fact.value})
                    retries += ok
                    (latest,) = await manager.list()
            after = json.loads(latest.content)
            result["rebase_commits"] = retries
            result["after_rebase"] = sum(
                after.get(f.key) == f.value for _, f in proposals
            )
        await manager.close()
        return result

    return attempts, asyncio.run(inspect())


def _ledger(root, pool, proposals, grouped):
    initial = FactLedger(root, SCOPE)
    seed = Fact(topic=TOPIC, key="环境", value="联调", quote="发布环境为联调。")
    base = initial.begin("seed", {"initial": seed.quote})
    if base is None or initial.commit(base, {"initial": (seed,)}) != 1:
        raise RuntimeError("seed failed")
    batches = (
        [("parent", dict(proposals))]
        if grouped
        else [(src, {src: fact}) for src, fact in proposals]
    )
    jobs = []
    retries = []

    def writer(db, ticket, facts):
        def submit(barrier):
            barrier.wait()
            start = time.perf_counter_ns()
            count = db.commit(ticket, facts)
            return count, _millis(start)

        return submit

    for batch, items in batches:
        handle = FactLedger(root, SCOPE)
        sources = {src: fact.quote for src, fact in items.items()}
        ticket = handle.begin(batch, sources)
        if ticket is None:
            raise RuntimeError("unexpected completed batch before first commit")
        if ticket.known != (seed,):
            raise RuntimeError("writer did not see the frozen initial state")
        facts = {s: (f,) for s, f in items.items()}
        jobs.append(writer(handle, ticket, facts))
        retries.append((batch, sources, ticket, facts))
    attempts = _parallel(pool, jobs)
    db = FactLedger(root, SCOPE)
    current, conflicts = db.records(), set(db.conflicts())
    key = identity(proposals[0][1])
    options = db.candidates(key)
    skipped = 0
    for batch, sources, ticket, facts in retries:
        skipped += db.begin(batch, sources) is None
        if db.commit(ticket, facts) != 0:
            raise RuntimeError("ticket replay wrote new data")
    reopened = FactLedger(root, SCOPE)
    stable = (
        reopened.records() == current
        and set(reopened.conflicts()) == conflicts
        and reopened.candidates(key) == options
    )
    records = [r for r in current if r.fact.key not in SEED]
    return attempts, dict(
        state={r.fact.key: r.fact.value for r in current},
        visible_conflict=key in conflicts,
        review_candidates=sorted({f.value for _, f in options}),
        conflicts=sorted(conflicts),
        sources=sorted(s for r in records for s in r.sources),
        versions=[r.version for r in records],
        idempotent_skips=skipped,
        replay_stable=stable,
    )


def _trial(root, pool, case, arm, n):
    proposals = _proposals(case, n)
    if arm == "revision":
        attempts, result = _revision(root, pool, proposals, case)
    else:
        attempts, result = _ledger(root, pool, proposals, arm == "siblings")
    state = result["state"]
    old_ok = all(state.get(key) == value for key, value in SEED.items())
    correct = sum(state.get(f.key) == f.value for _, f in proposals)
    disputed = case == "conflict" and n > 1
    if disputed:
        result["withheld"] = proposals[0][1].key not in state
        if arm != "revision":
            result["all_reviewable"] = set(result["review_candidates"]) == {
                f.value for _, f in proposals
            }
    if case in {"redelivery", "support"} and arm != "revision":
        result["exact_support"] = len(result["versions"]) == 1 and result[
            "sources"
        ] == sorted({s for s, _ in proposals})
    return dict(
        threads=len(attempts),
        ms=[elapsed for _, elapsed in attempts],
        writes=[count for count, _ in attempts],
        retained=correct if not disputed else None,
        seed_preserved=old_ok,
        **result,
    )


def _summary(rows):
    elapsed = sorted(t for r in rows for t in r["ms"])
    # Nearest-rank P95, including time waiting for the store's write lock.
    stats = dict(
        rounds=len(rows),
        commits=len(elapsed),
        commit_p95_ms=elapsed[ceil(0.95 * len(elapsed)) - 1],
        rounds_with_visible_conflict=sum(r["visible_conflict"] for r in rows),
        unchanged_after_replay=sum(r["replay_stable"] for r in rows),
        seed_preserved=sum(r["seed_preserved"] for r in rows),
    )
    for key in (
        "retained",
        "rebase_commits",
        "after_rebase",
        "withheld",
        "all_reviewable",
        "exact_support",
        "idempotent_skips",
        "replay_rejected",
    ):
        if rows[0].get(key) is not None:
            stats[key] = sum(r[key] for r in rows)
    if "revision" in rows[0]:
        stats["cas_rejections"] = sum(r["writes"].count(0) for r in rows)
    return stats


def _fingerprints():
    folder = Path(__file__).resolve().parents[2] / "app" / "memory"
    paths = [folder / f"{name}.py" for name in ("ledger", "facts", "manager", "store")]
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in [*paths, Path(__file__)]
    }


def run(rounds):
    before = _fingerprints()
    results = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for n in (1, 2, 4, 8):
            for case in CASES:
                # Siblings require distinct source IDs. Exact redelivery is
                # measured as concurrent repeats of one parent operation.
                arms = ARMS[:2] if case == "redelivery" else ARMS
                series = {arm: [] for arm in arms}
                for r in range(rounds):
                    order = arms[r % len(arms) :] + arms[: r % len(arms)]
                    for arm in order:
                        with tempfile.TemporaryDirectory() as path:
                            row = _trial(Path(path), pool, case, arm, n)
                        series[arm].append(row)
                for arm, rows in series.items():
                    summary = _summary(rows)
                    label = f"{case}/{n}/{arm}"
                    results[label] = dict(summary=summary, rows=rows)
                    print(label, summary, flush=True)
    if _fingerprints() != before:
        raise RuntimeError("memory source changed during measurement, rerun")
    return dict(
        python=platform.python_version(),
        system=platform.system(),
        sqlite=sqlite3.sqlite_version,
        sha256=before,
        rounds=rounds,
        protocol={
            "workload": "Synthetic pre-extracted fields, one existing object. No LLM.",
            "revision": "One Markdown CAS per worker, hybrid search disabled. "
            "after_rebase also retries rejected disjoint edits serially.",
            "ledger": "One SQLite handle per worker. All begin before any commit.",
            "siblings": "One host commit for N sources, one writer thread.",
            "timing": "Per-attempt wall ms including lock wait and rejection. "
            "Excludes setup, begin, snapshot reads, retries, models and teardown.",
            "conflict": "Different values for one new field. Test when N > 1. "
            "CAS errors are counted separately from durable conflict markers.",
            "support": "Distinct sources confirm one value. Redelivery reuses one ID.",
            "retained": "Matching proposals. Only disjoint has N distinct fields.",
        },
        results=results,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--rounds", type=int, default=10)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("rounds must be positive")
    data = run(args.rounds)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf8"
    )


if __name__ == "__main__":
    main()
