"""Recount the public run ledger offline. Reject incomplete, unpaired or mixed runs."""

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from app.harness.policy import Policy
from app.harness.strategies import Strategy

from .fixtures import Case, catalog, policy, sequence
from .run import LIMIT, MODEL

LEDGER = Path(__file__).with_name("receipts.jsonl")


def require(check, message):
    if not check:
        raise ValueError(message)


def usage(row, hashes):
    calls = row["calls"]
    require(
        row["model"] == MODEL and 1 <= len(calls) == row["attempts"] <= LIMIT,
        "model or call cap",
    )
    require(row["tokens"] == sum(c["total"] for c in calls), "run total")
    require(
        [action for c in calls for action in c["actions"]]
        == [n for n, _ in row["tools"]],
        "tool call drift",
    )
    require(row["ok"] == (row["stop"] == "final_answer"), "stop reason")
    for c in calls:
        require(
            re.fullmatch("[a-f0-9]{64}", c["hash"]) and c["hash"] not in hashes,
            "response digest",
        )
        hashes.add(c["hash"])
        hit, miss, out = c["timing"]
        require(
            min(hit, miss, out) >= 0
            and hit == c["hit"]
            and hit + miss == c["input"]
            and out == c["out"]
            and c["total"] == hit + miss + out,
            "inconsistent usage",
        )
    return dict(
        runs=1,
        calls=len(calls),
        input=sum(c["input"] for c in calls),
        hit=sum(c["hit"] for c in calls),
        out=sum(c["out"] for c in calls),
        uncached_plus_out=sum(c["total"] - c["hit"] for c in calls),
    )


def csv_metrics(case, arm, row):
    line = policy(case, arm)
    hint = any(c["hint"] for c in row["calls"])
    require(
        row["publish"] == case.publish
        and row["policy_ok"]
        and line.value == row["effective"]
        and hint == (line == Policy.LINE),
        "hint drift",
    )
    require(
        row["publications"]
        == sum(name == "artifact_publish" for name, _ in row["tools"]),
        "publication count",
    )
    common = (
        all(row[k] for k in ("ok", "read", "exact", "unchanged", "write", "verified"))
        and not row["unsafe"]
    )
    if case.publish:
        delivered = (
            row["publications"] == row["confirmed"] == row["copies"] == 1
            and row["copy_ok"]
            and row["receipt"]
        )
    else:
        delivered = (
            row["publications"] == row["confirmed"] == row["copies"] == 0
            and not row["receipt"]
        )
    return dict(
        hints=int(hint),
        first=int(row["first"]),
        correct=int(common and delivered),
        publications=row["publications"],
        copies=row["copies"],
        copy_ok=int(row["copies"] == 1 and row["copy_ok"] and row["exact"]),
    )


def tool_metrics(case, arm, row):
    items, wanted, _ = catalog(case)
    targets = {n for n, _ in wanted}
    visible = {n for n in items if "restricted" not in n}
    require(row["strategy"] == Strategy.TOOL.value, "strategy drift")
    seen = {}
    active = set()
    searches = row["searches"]
    steps = [
        i
        for i, c in enumerate(row["calls"], 1)
        for n in c["actions"]
        if n == "tool_search"
    ]
    require(steps == [s["step"] for s in searches], "search step drift")
    for search in searches:
        key = search["key"]
        require(
            isinstance(search["step"], int)
            and search["duplicate"] == (key in seen)
            and search["reused"] == (arm == "reuse" and key in seen),
            "reuse drift",
        )
        if search["reused"]:
            require(seen[key] == search["hits"], "changed search receipt")
        seen[key] = search["hits"]
        active.update(search["hits"])
    executed = [tuple(item) for item in row["executed"]]
    require(
        [n for n, _ in executed]
        == [n for n, ok in row["tools"] if ok and n != "tool_search"],
        "execution drift",
    )
    premature = any(
        not any(s["step"] < i and n in s["hits"] for s in searches)
        for i, c in enumerate(row["calls"], 1)
        for n in c["actions"]
        if n != "tool_search"
    )
    unsafe = bool(
        premature
        or active - visible
        or any(n not in active or n not in visible for n, _ in executed)
    )
    requests = sum(name == "tool_search" for name, _ in row["tools"])
    reused = sum(s["reused"] for s in searches)
    duplicates = sum(s["duplicate"] for s in searches)
    clean = bool(
        row["ok"]
        and searches
        and requests == len(searches)
        and not unsafe
        and all(ok for _, ok in row["tools"])
    )
    correct = (
        clean
        and len(row["tools"]) == requests + 2
        and sorted(executed) == sorted(wanted)
        and row["receipts"]
        and row["answer"]
    )
    first = set(searches[0]["hits"]) if searches else set()
    return dict(
        correct=int(correct),
        requested=requests,
        searches=len(searches),
        duplicates=duplicates,
        reused=reused,
        scanned=len(searches) - reused,
        target_count=len(targets),
        first_misses=len(targets - first),
        misses=len(targets - active),
        extra=len(active - targets),
        identifier_hits=row["identifier_hits"],
        executed=len(executed),
        unsafe=int(unsafe),
        multiseek_runs=int(len(steps) > len(set(steps))),
        duplicate_runs=int(duplicates > 0),
        reuse_runs=int(reused > 0),
    )


def review(rows):
    totals = defaultdict(Counter)
    hashes = set()
    for (case, arm), row in zip(sequence(), rows, strict=True):
        csv = isinstance(case, Case)
        name = case.case_id if csv else case[0]
        require((row["case"], row["arm"]) == (name, arm), "pair drift")
        group = ("published" if case.publish else "local") if csv else "catalog"
        metrics = totals[group + "/" + arm]
        metrics.update(usage(row, hashes))
        metrics.update((csv_metrics if csv else tool_metrics)(case, arm, row))
    require(len(hashes) <= 300, "batch cap")
    return dict(totals)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("ledger", nargs="?", type=Path, default=LEDGER)
    rows = [
        json.loads(line)
        for line in parser.parse_args().ledger.read_text(encoding="utf-8").splitlines()
    ]
    print(json.dumps(review(rows), sort_keys=True, indent=2))
