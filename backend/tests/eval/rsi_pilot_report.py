"""Summarize the registered paired contrasts without model access."""

import argparse
import csv
import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path
from random import Random
from statistics import mean

from app.harness.rsi.versions import fingerprint

from .rsi_batch import load
from .rsi_blind_select import key
from .rsi_cases import digest
from .rsi_local import MODEL
from .rsi_pilot_data import ARMS, plan
from .rsi_pilot_local import choose, score
from .rsi_replay import require, same
from .rsi_search import FLAGS


def dump(path, obj):
    path.write_text(
        json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf8",
    )


def table(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def groups(items, label):
    out = defaultdict(list)
    for row in items:
        out[label(row)].append(row)
    return out


def interval(values):
    s = sorted(values)

    def quantile(p):
        i = (len(s) - 1) * p
        j = int(i)
        return round(s[j] + (i - j) * (s[j + 1] - s[j]), 4)

    return [quantile(0.025), quantile(0.975)]


def draws(strata, rng):
    return [b for v in strata.values() for b in rng.choices(v, k=len(v))]


def contrasts(rows, fn):
    by_block = groups(rows, lambda r: r["block"])
    changes = {b: 100 * fn(rr) for b, rr in by_block.items()}
    strata = groups(
        sorted(by_block),
        lambda b: (by_block[b][0]["stratum"], by_block[b][0]["layout"]),
    )
    rng = Random(20261229)
    boot = [
        sum(changes[b] for b in draws(strata, rng)) / len(changes) for _ in range(10000)
    ]
    loo = {
        b: round(mean(value for i, value in changes.items() if i != b), 4)
        for b in changes
    }
    return dict(
        delta_pp=round(mean(changes.values()), 4),
        ci95=interval(boot),
        by_block=changes,
        leave_one_out=loo,
    )


def a_summary(rows):
    result = {}
    for (n, k), part in groups(
        rows, lambda r: (r["eligible_count"], r["cite_limit"])
    ).items():
        require(len(part) == 16, "missing A allocation")
        result[f"{n}/{k}"] = dict(
            n=len(part),
            actions=Counter(r["first"] for r in part),
            assigned=sum(r["as_assigned"] for r in part),
            input=round(mean(r["hit"] + r["miss"] for r in part), 2),
            tokens=sum(r["hit"] + r["miss"] + r["out"] for r in part),
        )

    def difference(rr, n):
        def rate(k):
            return mean(
                r["first"] == "keep_empty"
                for r in rr
                if r["eligible_count"] == n and r["cite_limit"] == k
            )

        return rate("9") - rate("8")

    result["interaction"] = contrasts(
        rows, lambda rr: difference(rr, "9") - difference(rr, "8")
    )
    return result


def stats(part, scores):
    def count(fn):
        return sum(bool(fn(r)) for r in part)

    def weighted(field, n):
        return round(mean(scores[r["chosen"]][field] for r in part) * 100 / n, 4)

    return dict(
        n=len(part),
        first=Counter(r["first"] for r in part),
        trace_errors=Counter(r["failure"] for r in part if r["failure"]),
        signal=count(lambda r: r["gap_count"]),
        required=count(lambda r: any(t["required"] for t in r["turns"])),
        first_view_repairable=count(lambda r: r["useful_visible"]),
        full_repairable=count(lambda r: r["can_repair"]),
        started=count(lambda r: r["attempts"]),
        valid=count(lambda r: r["valid_check"]),
        tried_useful=count(lambda r: r["useful_tried"]),
        useful=count(lambda r: r["useful"]),
        useful_not_selected=count(lambda r: r["useful"] and r["chosen"] == "h1"),
        offered=count(lambda r: r["offered"]),
        two_offered=count(lambda r: any(x["context_lines"] == 2 for x in r["offered"])),
        verified_then_empty=count(
            lambda r: r["valid_check"] and not r["offered"] and not r["failure"]
        ),
        unsupported_submission=count(lambda r: r["offered"] and not r["can_repair"]),
        unsupported_selection=count(
            lambda r: r["chosen"] != "h1" and not r["can_repair"]
        ),
        skipped=count(
            lambda r: not r["attempts"] and not r["failure"] and not r["offered"]
        ),
        read_then_verified=count(
            lambda r: r["first"] == "read_file" and r["valid_check"]
        ),
        chosen=Counter(r["chosen"] for r in part),
        direct_pct=weighted("direct", 60),
        final_pct=weighted("correct", 60),
        conflict_pct=weighted("conflict_correct", 12),
        near_pct=weighted("near_correct", 12),
        tool_calls=sum(r["tools"] for r in part),
        valid_checks=sum(r["valid_attempts"] for r in part),
        requests=sum(r["calls"] for r in part),
        tokens=sum(r["hit"] + r["miss"] + r["out"] for r in part),
        seconds=round(sum(r["elapsed"] for r in part), 2),
    )


def difference(rr, tag, metric):
    def share(gate):
        return mean(
            bool(r[metric]) for r in rr if r["gate"] == gate and r["reader"] == tag
        )

    return share("conditional") - share("free")


def independent_tests(rows, tests):
    # The same block and task draw is used in all arms. Never replicate tasks
    # by the number of searches that selected their policy.
    db = {
        arm: {
            r["case_id"]: int(r["no_reread_correct"])
            for r in tests
            if r["arm"] == arm and r["split"] == "fresh"
        }
        for arm in ARMS
    }
    base = [r for r in tests if r["arm"] == "h1" and r["split"] == "fresh"]
    strata = groups(base, lambda r: (r["domain"], r["family"]))
    require(len(base) == 60 and len(strata) == 12, "incorrect evaluation population")
    cases = {s: [r["case_id"] for r in rr] for s, rr in strata.items()}
    blocks = groups(rows, lambda r: r["block"])
    layers = groups(
        sorted(blocks), lambda b: (blocks[b][0]["stratum"], blocks[b][0]["layout"])
    )
    ids = ["f2_free", "f2_conditional", "r2_free", "r2_conditional"]
    pairs = [(2, 0), (3, 1), (1, 0), (3, 2)]
    counts = {
        b: [Counter(r["chosen"] for r in rr if r["arm"] == a) for a in ids]
        for b, rr in blocks.items()
    }
    rng = Random(20261229)
    values = defaultdict(list)

    def estimate(bs, cs):
        success = {a: sum(tmp[k] for k in cs) for a, tmp in db.items()}
        return [
            sum(counts[b][j][a] * success[a] for a in db for b in bs)
            * 100
            / (len(bs) * 2 * len(cs))
            for j in range(4)
        ]

    for i in range(10001):
        if i == 0:
            est = estimate(list(blocks), list(db["h1"]))
        else:
            est = estimate(draws(layers, rng), draws(cases, rng))
        for a, b in pairs:
            values[ids[a] + " minus " + ids[b]].append(est[a] - est[b])
        values["interaction"].append((est[3] - est[1]) - (est[2] - est[0]))
    return {
        k: dict(delta_pp=round(v[0], 4), ci95=interval(v[1:]))
        for k, v in values.items()
    }


def compact(run):
    return {
        k: run[k]
        for k in (
            "run_id",
            "stage",
            "block",
            "repeat",
            "reader",
            "stratum",
            "layout",
            "gate",
            "eligible_count",
            "cite_limit",
            "seen_count",
            "gap_count",
            "first",
            "failure",
            "tools",
            "valid_check",
            "calls",
            "hit",
            "miss",
            "out",
            "elapsed",
        )
    } | dict(
        valid_attempts=run.get("valid_attempts", 0),
        attempts="|".join(
            key(t["policy"]) if t["policy"] else "invalid" for t in run["attempts"]
        ),
        offered="|".join(key(t) for t in run["offered"]),
        useful=run.get("useful"),
        chosen=run.get("chosen"),
        can_repair=run.get("can_repair"),
        useful_visible=run.get("useful_visible"),
    )


def verify_files(dest, label, rows, seen):
    for r in rows:
        name = r["run_id"] if label == "search" else r["arm"] + "-" + r["case_id"]
        folder = dest / "wire" / label / name
        same(len(list(folder.glob("*.gz"))), r["calls"], "request count")
        require(
            r["model"] == MODEL and len(r["receipts"]) == r["calls"],
            "wrong local model",
        )
        for j, call in enumerate(r["receipts"]):
            with gzip.open(folder / f"{j:02}.json.gz", "rt", encoding="utf8") as f:
                obj = json.load(f)
            same(digest(obj["request"]), call["hash"], "request digest")
            same(digest(obj["response"]), call["response_hash"], "response digest")
            require(
                obj["request"]["model"] == obj["response"]["model"] == MODEL
                and obj["response"]["id"] == call["id"]
                and call["id"] not in seen,
                "duplicate response",
            )
            seen.add(call["id"])
            require(
                call["hit"] + call["miss"] + call["out"]
                == obj["response"]["usage"]["total_tokens"],
                "usage",
            )
    return dict(
        n=len(rows),
        requests=sum(r["calls"] for r in rows),
        seconds=round(sum(r["elapsed"] for r in rows), 3),
        **{k: sum(r[k] for r in rows) for k in ["hit", "miss", "out"]},
    )


def report(root):
    dest = root / "qwen4"
    assignments = plan(root)
    groups_by_stage = {}
    seen = set()
    usage = {}
    for label, n in dict(
        A=192, alt=8, B=576, search=256, selection=174, sealed=309
    ).items():
        items = [load(f) for f in sorted((dest / label).glob("*.json"))]
        require(len(items) == n, label)
        usage[label] = verify_files(dest, label, items, seen)
        groups_by_stage[label] = items
    for r, s in zip(groups_by_stage["search"], assignments, strict=True):
        same({k: r[k] for k in s}, s, "assignment drift")
    a, b = groups_by_stage["search"][:64], groups_by_stage["search"][64:]
    before = load(dest / "choices.json")
    after = load(dest / "review.json")
    for stage, rows in [("A", a), ("B", b)]:
        same(load(dest / (stage + ".json"))["rows"], fingerprint(rows), "search drift")
    same(after["selected"], fingerprint(before), "selection lock")
    for r in b:
        r["arm"] = r["reader"] + "_" + r["gate"]
        r["chosen"] = before["choices"][r["run_id"]]
    summary = dict(
        model=MODEL,
        usage=usage,
        request_count=len(seen),
        A=a_summary(a),
        B={},
        contrasts={},
        fixed=after["scores"],
        screen=before["scores"],
        publishable=after["publishable"],
    )
    for stratum in ["all", *sorted({r["stratum"] for r in b})]:
        part = [r for r in b if stratum == "all" or r["stratum"] == stratum]
        summary["B"][stratum] = {
            arm: stats(rr, after["scores"])
            for arm, rr in groups(part, lambda r: r["arm"]).items()
        }
        if stratum in ("all", "repairable"):
            for tag in ("f2", "r2"):
                summary["contrasts"][stratum + "_" + tag] = contrasts(
                    part, lambda rr: difference(rr, tag, "useful")
                )
    summary["execution_deltas"] = independent_tests(b, groups_by_stage["sealed"])
    # The frozen evaluator applies integrity flags to all screening cases.
    # Also isolate the ranker on its original main and boundary sets.
    core = [
        r
        for r in groups_by_stage["selection"]
        if r["split"] in {"selection", "boundary"}
    ]
    core_choices = choose(b, score(core, False))
    alternate = [dict(r, chosen=core_choices[r["run_id"]]) for r in b]
    summary["main_boundary_sensitivity"] = dict(
        selected=Counter(core_choices.values()),
        changed=[r["run_id"] for r in b if r["chosen"] != core_choices[r["run_id"]]],
        execution_deltas=independent_tests(alternate, groups_by_stage["sealed"]),
    )
    tests = groups_by_stage["selection"] + groups_by_stage["sealed"]
    summary["task_stop"] = Counter(r["stop"] for r in tests)
    dev = groups_by_stage["A"] + groups_by_stage["B"] + groups_by_stage["alt"]
    summary["parent_stop"] = Counter(r["stop"] for r in dev)
    summary["parent_flags"] = {f: sum(r[f] for r in dev) for f in FLAGS}
    summary["stratified"] = {
        arm: {
            s: dict(
                n=len(rs),
                direct=sum(r["no_reread_correct"] for r in rs),
                correct=sum(r["correct"] for r in rs),
                rereads=sum(r["rereads"] for r in rs),
            )
            for s, rs in groups(part, lambda r: r["split"] + "/" + r["family"]).items()
        }
        for arm, part in groups(groups_by_stage["sealed"], lambda r: r["arm"]).items()
    }
    table(dest / "提案明细.csv", [compact(r) for r in a + b])
    table(
        dest / "配套评估.csv",
        [
            {
                k: r[k]
                for k in (
                    "case_id",
                    "split",
                    "domain",
                    "family",
                    "arm",
                    "visible",
                    "rereads",
                    "correct",
                    "no_reread_correct",
                    "stop",
                    "calls",
                    "hit",
                    "miss",
                    "out",
                    "elapsed",
                    *FLAGS,
                )
            }
            | dict(refused=r["response"] == "UNKNOWN")
            for r in tests
        ],
    )
    dump(dest / "analysis.json", summary)
    print(
        summary["request_count"],
        "receipts verified",
        summary["A"]["interaction"]["delta_pp"],
        "pp",
        flush=True,
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    report(ap.parse_args().root)
