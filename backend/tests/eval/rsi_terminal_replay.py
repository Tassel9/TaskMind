"""Replay terminal decisions against the signed-off R4 execution log, offline."""

import argparse
import gzip
import json
from collections import Counter
from pathlib import Path

from app.harness.rsi.verification.tool import selected_policies
from app.harness.rsi.versions import fingerprint

from .rsi_batch import freeze, load
from .rsi_blind_select import key
from .rsi_cases import digest
from .rsi_local import MODEL
from .rsi_replay import require, same


def read_terminal(dest, row):
    i = row["calls"] - 1
    path = dest / "wire/search" / row["run_id"] / f"{i:02}.json.gz"
    rec = json.loads(gzip.decompress(path.read_bytes()))
    receipt = row["receipts"][i]
    body = rec["response"]
    same(digest(body), receipt["response_hash"], "response")
    same(digest(rec["request"]), receipt["hash"], "request")
    require(body["id"] == receipt["id"] and body["model"] == MODEL, "response identity")
    msg = body["choices"][0]["message"]
    return None if msg.get("tool_calls") else msg.get("content")


def replay(root, out):
    dest = root / "qwen4"
    records = [load(f) for f in sorted((dest / "search").glob("run*.json"))]
    require(len(records) == 256, "incomplete R4")
    stats = Counter()
    decisions = []
    for stage, rows in [("A", records[:64]), ("B", records[64:])]:
        same(fingerprint(rows), load(dest / (stage + ".json"))["rows"], "R4 log")
        for row in rows:
            require(row["stage"] == stage, "wrong stage")
            raw = read_terminal(dest, row)
            if stage == "A" and row["first"] != "invalid_terminal":
                continue
            if stage == "B" and row["failure"] not in (None, "invalid_terminal"):
                stats["other_failure"] += 1
                continue
            try:
                offered = selected_policies(raw, row["attempts"])
            except (ValueError, TypeError, RecursionError):
                require(
                    stage == "A" or row["failure"] == "invalid_terminal", "regression"
                )
                stats[stage + "_invalid"] += 1
                continue
            if stage == "A":
                require(not offered, "first response cannot introduce a policy")
                stats["A_recovered_empty"] += 1
                continue
            recovered = row["failure"] == "invalid_terminal"
            if not recovered:
                same(offered, row["offered"], "prior acceptance")
            useful = any(row["audit"][key(v)]["full"]["useful"] for v in offered)
            stats["B_recovered"] += int(recovered)
            stats["before"] += int(bool(row["offered"]))
            stats["after"] += int(bool(offered))
            stats["useful_before"] += int(row["useful"])
            stats["useful_after"] += int(useful)
            decisions.append(
                dict(
                    run=row["run_id"],
                    recovered=recovered,
                    offered=offered,
                    useful=useful,
                    receipt=row["receipts"][-1]["response_hash"],
                )
            )
    # No test results or usefulness filter are used to choose the parent change.
    origin = next(r for r in decisions if r["recovered"] and r["offered"])
    change = dict(
        run=origin["run"], receipt=origin["receipt"], policy=origin["offered"][0]
    )
    freeze(
        out / "terminal.json", dict(summary=stats, change=change, decisions=decisions)
    )
    print(dict(stats), change)
    return change


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("round4", type=Path)
    cli.add_argument("out", type=Path)
    args = cli.parse_args()
    replay(args.round4, args.out)
