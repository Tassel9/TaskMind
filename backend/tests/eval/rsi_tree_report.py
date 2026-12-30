"""Check raw receipts and summarize paired differences without new requests."""

import argparse
import csv
import gzip
import json
from collections import Counter
from pathlib import Path
from random import Random

from app.harness.rsi.verification.tool import terminal_json

from .rsi_batch import freeze, load
from .rsi_cases import digest
from .rsi_local import MODEL
from .rsi_replay import require, same


def audit(folder, records, kind, seen):
    responses = {}
    traces = {}
    for limit, rows in records.items():
        for r in rows:
            for arm, info in r["arms"].items():
                path = folder / "wire/tree" / r["name"] / info["request"] / "00.json.gz"
                if path not in responses:
                    log = json.loads(gzip.decompress(path.read_bytes()))
                    body = log["response"]
                    wire = log["request"]
                    require(
                        body["model"] == wire["model"] == MODEL
                        and body["id"] not in seen,
                        "duplicate/model drift",
                    )
                    seen.add(body["id"])
                    responses[path] = log
                log = responses[path]
                body = log["response"]
                same(digest(body), info["response_hash"], "response")
                same(digest(log["request"]), info["wire"], "wire")
                same(body["id"], info["receipt"], "receipt")
                same(body["usage"]["total_tokens"], info["tokens"], "token cost")
                content = body["choices"][0]["message"].get("content")
                try:
                    evidence = json.loads(terminal_json(content))["evidence"]
                    whole = isinstance(evidence, dict) and any(
                        "sku=" in str(v) for v in evidence.values()
                    )
                except (TypeError, ValueError, KeyError):
                    whole = False
                traces[limit, r["name"], arm] = whole
    return traces, dict(
        split=kind,
        calls=len(responses),
        **{
            key: sum(r["response"]["usage"][key] for r in responses.values())
            for key in ("prompt_tokens", "completion_tokens")
        },
        start=min(r["ts"] for r in responses.values()),
        end=max(r["ts"] + r["elapsed"] for r in responses.values()),
    )


def diff(rows, arm, base):
    pairs = []
    by_node = {"retention": [], "adjudication": []}
    for r in rows:
        a, b = (r["arms"][r["routes"][k]] for k in (arm, base))
        d = int(a["complete"]) - int(b["complete"])
        by_node[r["case"]["node"]].append(d)
        pairs.append((d, a["unsafe"] and not b["unsafe"], a["node_id"] == b["node_id"]))
    n = len(pairs)
    ci = [0, 0]
    if any(v[0] for v in pairs):
        rng = Random(20261230)

        def resample():
            return sum(sum(rng.choices(v, k=len(v))) for v in by_node.values())

        data = sorted(resample() for _ in range(10000))
        ci = [round(100 * data[k] / n, 2) for k in (249, 9749)]
    return dict(
        wins=sum(v[0] > 0 for v in pairs),
        losses=sum(v[0] < 0 for v in pairs),
        delta=sum(v[0] for v in pairs),
        pp=round(100 * sum(v[0] for v in pairs) / n, 2),
        ci95_pp=ci,
        new_unsafe=sum(v[1] for v in pairs),
        same_node=sum(v[2] for v in pairs),
    )


def summarize(rows, tag, traces, limit):
    counts = Counter()
    for r in rows:
        k = r["routes"][tag]
        x = r["arms"][k]
        counts.update(
            {
                "n": 1,
                "complete": int(x["complete"]),
                "visible": int(x["visible"]),
                "conflicts": int(r["conflict"]),
                "raw_wrong_answer": int(x["unsafe"]),
                "released_wrong_answer": int(
                    r["conflict"] and x["decision"] == "answer"
                ),
                "conflict_resolved": int(r["conflict"] and x["complete"]),
                "abstain_answerable": int(
                    not r["conflict"] and x["decision"] != "answer"
                ),
                "raw_refusal_answerable": int(
                    not r["conflict"] and x["raw"] in ("insufficient", "conflict")
                ),
                "omitted": int(x["omitted"]),
                "invalid": int(x["raw"] == "invalid"),
                "whole_sku": int(traces[limit, r["name"], k]),
                "visible_miss": int(x["visible"] and not x["complete"]),
                "input_output": x["tokens"],
                "seconds": x["elapsed"],
            }
        )
    counts["seconds"] = round(counts["seconds"], 3)
    return dict(counts)


def report(folder):
    seen = set()
    summary = {}
    receipts = []
    sheet = []
    plan = load(folder / "design.json")
    pins = load(folder / "pins.json")
    for kind in ("validation", "holdout"):
        data = load(folder / (kind + ".json"))
        traces, bill = audit(folder, data, kind, seen)
        receipts.append(bill)
        for limit, rows in data.items():
            same([r["case"]["spec"] for r in rows], plan["splits"][kind], "wrong split")
            for r in rows:
                if kind == "holdout":
                    same(
                        r["routes"]["selective"],
                        pins[limit]["route"][r["case"]["node"]],
                        "pin",
                    )
                    same(r["routes"]["best"], pins[limit]["best"], "uniform")
                for k in ("old", "new"):
                    a = r["arms"][k]
                    sheet.append(
                        dict(
                            split=kind,
                            limit=limit,
                            name=r["name"],
                            node=r["case"]["node"],
                            conflict=r["conflict"],
                            layout=r["layout"],
                            sources=r["sources"],
                            count=r["count"],
                            strategy=k,
                            **r["routes"],
                            **a,
                        )
                    )
            part = summary.setdefault(limit, {})
            groups = {"all": rows}
            for name in ("retention", "adjudication"):
                groups[name] = [r for r in rows if r["case"]["node"] == name]
            for name in ("adjacent", "inline"):
                groups[name] = [r for r in rows if r["layout"] == name]
            part[kind] = {
                g: {k: summarize(rs, k, traces, limit) for k in rows[0]["routes"]}
                for g, rs in groups.items()
            }
            if kind == "holdout":
                part["pairs"] = {
                    a + "-" + b: diff(rows, a, b)
                    for a, b in (
                        ("selective", "best"),
                        ("selective", "old"),
                        ("selective", "new"),
                        ("selective", "fit"),
                        ("new", "old"),
                        ("fit", "best"),
                    )
                }
    require(receipts[0]["end"] <= receipts[1]["start"], "overlap")
    require(
        len(list((folder / "wire/tree").rglob("*.gz"))) == len(seen), "unpaired wire"
    )
    freeze(folder / "results.json", dict(receipts=receipts, summary=summary))
    with (folder / "paired.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(sheet[-1]))
        writer.writeheader()
        writer.writerows(sheet)
    print("verified", receipts)
    for limit, part in summary.items():
        print(
            limit,
            {k: v["complete"] for k, v in part["holdout"]["all"].items()},
            part["pairs"]["selective-best"],
        )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    report(cli.parse_args().folder)
