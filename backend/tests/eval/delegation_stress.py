"""Exercise TaskMind's durable child inbox. No model, user data or external I/O.

Run from backend: python -m tests.eval.delegation_stress --output <json>
Each trial combines contention, a cancelled consumer and exact replay checks.
Connections belong to independent Store instances using the same local SQLite file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sqlite3
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from pathlib import Path

from app.delegation.store import Store

OWNER = "owner"
PARENT = "parent"
OTHER = "unrelated"
STEER = "apply-policy-v2"
ROLES = ("initial", "cancelled", "retry", "review")


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def parallel(pool, n, path, fn):
    """Give every call its own Store. Start the measurement after the barrier."""
    barrier = threading.Barrier(n, timeout=15)

    def worker(i):
        store = Store(path)
        barrier.wait()
        start = time.perf_counter_ns()
        result = fn(store, i)
        return result, round((time.perf_counter_ns() - start) / 1e6, 4)

    jobs = [pool.submit(worker, i) for i in range(n)]
    results, latencies = zip(*(job.result(timeout=20) for job in jobs), strict=True)
    return results, latencies


def denied(expected, func, *args):
    try:
        func(*args)
    except expected:
        return True
    return False


def messages(prompt):
    return json.loads(prompt.splitlines()[-1])


def trial(pool, path, n):
    store = Store(path)
    store.initialize()
    first = store.submit(OWNER, PARENT, ROLES[0], ROLES[0], None)
    sid = first["session_id"]
    initial = first["job_id"]
    cancelled, retry, review = (
        store.submit(OWNER, PARENT, role, role, sid)["job_id"] for role in ROLES[1:]
    )
    # Contending callers can own one execution, even when all claim the same job.
    claims, _ = parallel(pool, n, path, lambda s, i: s.claim(OWNER, initial))
    winners = [(row, work) for row, work in claims if work is not None]
    require(len(winners) == 1, "Duplicate or absent writer for initial job")
    row, work = winners[0]
    run = row["run_id"]
    blocked, _ = parallel(
        pool, n, path, lambda s, i: s.claim(OWNER, (cancelled, retry, review)[i % 3])
    )
    require(all(w is None for _, w in blocked), "Multiple jobs running per child")

    def send(s, text, delivery, request):
        return s.send(OWNER, PARENT, sid, text, delivery, request)

    duplicates, duplicate_ms = parallel(
        pool, n, path, lambda s, i: send(s, STEER, "steer", "same")
    )
    require(len({x["message_id"] for x in duplicates}) == 1, "Duplicate accepted")
    require(
        denied(ValueError, send, store, "conflicting input", "steer", "same"),
        "Mismatched replay accepted",
    )
    bodies = [f"note-{i}" for i in range(n)]
    distinct, unique_ms = parallel(
        pool, n, path, lambda s, i: send(s, bodies[i], "queue", bodies[i])
    )
    require(
        all(x["status"] == "accepted" for x in (*duplicates, *distinct)),
        "Premature acknowledgement",
    )
    foreign, _ = parallel(
        pool,
        n,
        path,
        lambda s, i: denied(
            PermissionError,
            s.send,
            OTHER,
            PARENT,
            sid,
            "forbidden",
            "queue",
            f"invalid-{i}",
        ),
    )
    require(all(foreign), "Cross-owner send accepted")
    expected = {STEER: duplicates[0]["message_id"]}
    expected.update({k: r["message_id"] for k, r in zip(bodies, distinct, strict=True)})
    store = Store(path)
    store.initialize()
    with store.tx(write=False) as db:
        inbox = list(db.execute("SELECT * FROM inbox ORDER BY seq"))
        require(
            not db.execute("SELECT * FROM receipts").fetchall(),
            "Receipt before terminal state",
        )
    require(
        len(inbox) == len(expected)
        and {r["body"]: r["mid"] for r in inbox} == expected,
        "Lost or repeated send",
    )
    queue = [{"source": "parent", "message": r["body"]} for r in inbox[1:]]
    update = store.finish(initial, run, "obsolete", {}, cursor=work["cursor"])
    require(
        update["status"] == "steered"
        and messages(update["task"]) == [{"source": "parent", "message": STEER}],
        "Failed to segregate steer from queued work",
    )
    require(not store.inbox(OWNER, 0, 20), "Published obsolete answer")

    def finalize(s, i):
        try:
            result = s.finish(initial, run, "v2", {}, cursor=update["cursor"], rounds=2)
        except RuntimeError:
            return False
        require(result["status"] == "completed", "Incorrect completion")
        return True

    commits, _ = parallel(pool, n, path, finalize)
    require(sum(commits) == 1, "Result committed more or less than once")
    taken, abandoned = store.claim(OWNER, cancelled)
    require(messages(abandoned["task"]) == queue, "Queued messages out of order")
    store.abandon(cancelled, taken["run_id"])
    require(
        denied(RuntimeError, store.finish, cancelled, taken["run_id"], "late", {}),
        "Cancelled job revived",
    )
    store = Store(path)
    store.initialize()
    retried, retry_work = store.claim(OWNER, retry)
    require(messages(retry_work["task"]) == queue, "Queue changed after abandonment")
    history = [(update["task"], "v2")]
    require(retry_work["history"] == history, "Invalid intermediate history")
    completed = store.finish(
        retry, retried["run_id"], "v3", {}, cursor=retry_work["cursor"]
    )
    require(completed["status"] == "completed", "Retry not completed")

    # Redelivery after commit must never reopen a message or create a new receipt.
    store = Store(path)
    store.initialize()
    for text, mid in expected.items():
        mode, key = ("steer", "same") if text == STEER else ("queue", text)
        got = send(store, text, mode, key)
        require(
            got["message_id"] == mid and got["status"] == "applied", "Replay changed"
        )
    final, inspection = store.claim(OWNER, review)
    require(
        inspection["history"] == [*history, (retry_work["task"], "v3")]
        and inspection["task"] == "review"
        and inspection["cursor"] == 0,
        "Committed message repeated or missing from history",
    )
    store.finish(review, final["run_id"], "ok", {})
    store = Store(path)
    store.initialize()
    with store.tx(write=False) as db:
        consumed = list(db.execute("SELECT * FROM inbox ORDER BY seq"))
        receipts = list(db.execute("SELECT job FROM receipts ORDER BY seq"))
        attempts = list(db.execute("SELECT attempts FROM jobs ORDER BY seq"))
    require(
        len(consumed) == len(expected)
        and [r["mid"] for r in consumed] == [r["mid"] for r in inbox]
        and all(
            r["applied"] == (initial if r["body"] == STEER else retry) for r in consumed
        ),
        "Incorrect persistent consumption state",
    )
    order = [initial, cancelled, retry, review]
    require(
        [x[0] for x in receipts] == order, "Missing, reordered or duplicate receipt"
    )
    require([x[0] for x in attempts] == [1, 1, 1, 1], "Incorrect claim count")
    page = store.inbox(OWNER, 0, 2)
    page.extend(store.inbox(OWNER, page[-1]["seq"], 2))
    require(
        [x["job_id"] for x in page] == order
        and [x["status"] for x in page]
        == ["completed", "cancelled", "completed", "completed"]
        and not store.inbox(OTHER, 0, 20)
        and not store.inbox(OWNER, page[-1]["seq"], 20),
        "Incorrect receipt pagination or isolation",
    )
    return dict(
        writers=n,
        unique_ms=unique_ms,
        duplicate_ms=duplicate_ms,
        counts=dict(
            trials=1,
            duplicate_requests=n,
            distinct_requests=n,
            duplicate_group_rows=1,
            persisted_messages=len(consumed),
            applied_once=len(consumed),
            committed_replays=len(expected),
            foreign_rejected=sum(foreign),
            conflicting_rejected=1,
            blocked_claims=len(blocked),
            first_job_writers=len(winners),
            first_job_commits=sum(commits),
            stale_finish_rejected=n - sum(commits),
            cancelled_finish_rejected=1,
            rebound_after_cancel=len(queue),
            terminal_receipts=len(receipts),
            history_checks=1,
        ),
    )


def fingerprints():
    base = Path(__file__).resolve().parents[2] / "app" / "delegation"
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (Path(__file__), base / "store.py", base / "mail.py")
    }


def evaluate(rounds):
    summary = {}
    totals = Counter()
    for width in (1, 2, 4, 8):
        with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(width) as pool:
            runs = [
                trial(pool, Path(folder) / f"trial-{i}.db", width)
                for i in range(rounds)
            ]
        counts = sum((Counter(row["counts"]) for row in runs), Counter())
        totals.update(counts)
        p95 = {}
        for k in ("unique_ms", "duplicate_ms"):
            values = sorted(v for row in runs for v in row[k])
            p95[k] = values[ceil(0.95 * len(values)) - 1]
        summary[width] = dict(counts=counts, p95=p95, runs=runs)
    return dict(totals=totals, by_width=summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or args.rounds < 1:
        parser.error("Use a new output path and at least one trial")
    before = fingerprints()
    result = evaluate(args.rounds)
    require(
        before == fingerprints(), "Source changed during run; rerun on stable snapshot"
    )
    result.update(
        python=platform.python_version(),
        os=platform.system(),
        sqlite=sqlite3.sqlite_version,
        sha256=before,
        rounds=args.rounds,
        method="Offline; separate connections and threads with barriers. "
        "Each group measures Store.send wall time in ms. "
        "P95 uses nearest rank. No process crash or live model.",
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf8") as out:
        json.dump(result, out, ensure_ascii=False, indent=2)
        out.write("\n")
    print(json.dumps(result["totals"], indent=2))


if __name__ == "__main__":
    main()
