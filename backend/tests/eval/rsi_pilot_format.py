"""Exploratory, post-hoc formatting check. Never updates the selection or a version."""

import argparse
import copy
import gzip
import json
import re
from collections import Counter
from pathlib import Path

from app.harness.preview_v2 import _unique_fields
from app.harness.rsi.verification.tool import Decision

from .rsi_batch import load
from .rsi_blind_select import key
from .rsi_pilot_report import a_summary, contrasts, difference, dump, groups, table
from .rsi_replay import require

FENCE = re.compile(r"\x60{3}json\r?\n([^\x60]+)\r?\n\x60{3}")


def unwrap(text, attempts):
    match = FENCE.fullmatch(text.strip())
    if not match or len(match[1]) > 500:
        return None
    raw = match[1]
    try:
        json.loads(raw, object_pairs_hook=_unique_fields)
        keep = Decision.model_validate_json(raw).keep
    except (ValueError, RecursionError, TypeError):
        return None
    if len(set(keep)) != len(keep) or any(i < 1 or i > len(attempts) for i in keep):
        return None
    return [
        key(attempts[i - 1]["policy"])
        for i in keep
        if attempts[i - 1]["status"] in ("partial", "pass")
    ]


def content(dest, run):
    path = dest / "wire/search" / run["run_id"] / f"{run['calls'] - 1:02}.json.gz"
    with gzip.open(path, "rt", encoding="utf8") as f:
        reply = json.load(f)["response"]
    require(reply["id"] == run["receipts"][-1]["id"], "unbound response")
    m = reply["choices"][0]["message"]
    return "" if m.get("tool_calls") else m.get("content") or ""


def inspect(root):
    dest = root / "qwen4"
    records = [load(f) for f in sorted((dest / "search").glob("*.json"))]
    require(len(records) == 256, "missing search")
    a = copy.deepcopy(records[:64])
    for r in a:
        if r["first"] == "invalid_terminal" and unwrap(content(dest, r), []) == []:
            r["first"] = "keep_empty"
    b = records[64:]
    out = dict(
        A_fence=a_summary(a), failure=Counter(r["failure"] or "accepted" for r in b)
    )
    for r in b:
        r["arm"] = r["reader"] + "_" + r["gate"]
        r["strict"] = [key(v) for v in r["offered"]]
        corrected = (
            unwrap(content(dest, r), r["attempts"])
            if r["failure"] == "invalid_terminal"
            else None
        )
        r["fence_only"] = corrected is not None
        r["adjusted"] = r["strict"] if corrected is None else corrected
        r["effective"] = any(
            r["audit"][name]["full"]["useful"] for name in r["adjusted"]
        )
        r["passed"] = any(t["status"] in ("partial", "pass") for t in r["attempts"])
        r["first_read"] = r["first"] == "read_file"
        r["successful_checks"] = sum(
            t["status"] in ("partial", "pass") for t in r["attempts"]
        )
    out["fence_only"] = sum(r["fence_only"] for r in b)
    out["fence_added"] = sum(bool(r["adjusted"]) and not r["strict"] for r in b)
    out["effective_added"] = sum(r["effective"] and not r["useful"] for r in b)
    out["outcomes"] = {}
    for s in ["all", "repairable", "negative", "conflict_only", "conflict_and_gap"]:
        rows = [
            r
            for r in b
            if s == "all"
            or s == r["stratum"]
            or s == "negative"
            and r["stratum"] in ("no_visible_gap", "misleading_gap")
        ]
        sub = {}
        for arm, part in groups(rows, lambda r: r["arm"]).items():
            sub[arm] = dict(
                n=len(part),
                **{
                    k: sum(bool(r[k]) for r in part)
                    for k in [
                        "first_read",
                        "attempts",
                        "valid_check",
                        "passed",
                        "useful_tried",
                        "strict",
                        "useful",
                        "fence_only",
                        "adjusted",
                        "effective",
                    ]
                },
                outputs=Counter("|".join(r["adjusted"]) or "none" for r in part),
            )
        if s in ("all", "repairable"):
            for tag in ("f2", "r2"):
                for metric in ("valid_check", "passed", "effective"):
                    sub[tag + "_" + metric] = contrasts(
                        rows, lambda rr: difference(rr, tag, metric)
                    )
        out["outcomes"][s] = sub
    dump(dest / "format-audit.json", out)
    table(
        dest / "格式诊断.csv",
        [
            {
                k: r[k]
                for k in (
                    "run_id",
                    "block",
                    "repeat",
                    "stratum",
                    "arm",
                    "first",
                    "failure",
                    "valid_check",
                    "passed",
                    "fence_only",
                    "useful",
                    "effective",
                )
            }
            | dict(strict="|".join(r["strict"]), adjusted="|".join(r["adjusted"]))
            for r in b
        ],
    )
    print(out["fence_only"], out["fence_added"], out["effective_added"])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    inspect(cli.parse_args().root)
