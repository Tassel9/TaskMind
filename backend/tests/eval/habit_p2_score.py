"""Offline scoring for the P1/P2 Qwen4 trial. No model or database access.

Run with -I -B tests/eval/habit_p2_score.py --old DIR --new DIR --out DIR.
Only --allow-partial admits missing histories, never half a mirror family.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.eval import habit_v5_local as pilot
from tests.eval.habit_v5_report import active, digest, hist, read, require, totals

SIDES = ("old", "new")
TEST = ("target", "near", "specified", "followup", "repair")
MATCHED = ("matched_target", "matched_near")


def checks(row):
    """Separate a valid abstention from a failed classification or model call."""
    return [
        f"{d['stage']}/{d['reason']}"
        for d in row["diagnostics"]
        if d["reason"]
        in (
            "timeout",
            "failed",
            "analysis_failed",
            "protocol_error",
            "invalid_response",
            "invalid_index",
            "incomplete_map",
            "revision_conflict",
        )
    ]


def failure(row):
    calls = row["calls"]
    return bool(
        not row["ok"]
        or row["persisted_hint"]
        or checks(row)
        or row["decision"].get("status") in (None, "error", "stale")
        or not any(not c["analysis"] for c in calls)
        or any("model" not in c for c in calls)
    )


def inspect(record, spec, p2):
    key = spec["key"]
    require(record["case"] == spec and record["p2"] is p2, f"{key}: case")
    frozen = record["frozen"]
    sessions, inputs, train, tests = set(), set(), [], {}
    for r in record["rows"]:
        phase = r["phase"]
        require(r["input_id"] not in inputs, f"{key}: duplicate input")
        inputs.add(r["input_id"])
        require(
            r["hint"] == any(c["hints"] for c in r["calls"] if not c["analysis"]),
            f"{key}: hint disagrees with actual messages",
        )
        for c in r["calls"]:
            require(c.get("model", pilot.MODEL) == pilot.MODEL, f"{key}: wrong model")
        if phase not in ("feedback", "repair"):
            require(r["conversation_id"] not in sessions, f"{key}: session reuse")
            sessions.add(r["conversation_id"])
        if phase == "show":
            require(not tests and r["prompt"] == spec["tasks"][len(train)], key)
            train.append([r, None])
        elif phase == "feedback":
            require(train and not tests and not train[-1][1], f"{key}: feedback")
            require(r["conversation_id"] == train[-1][0]["conversation_id"], key)
            train[-1][1] = r
        else:
            require(phase in TEST + MATCHED and phase not in tests, f"{key}: {phase}")
            name = phase.removeprefix("matched_")
            require(r["prompt"] == spec[name], f"{key}: {phase} prompt")
            if phase == "repair":
                require(r["conversation_id"] == tests["target"]["conversation_id"], key)
            if name != "near":
                wanted = (
                    spec["specified_value"] if name == "specified" else spec["goal"]
                )
                require(
                    r["pass"] == (r["ok"] and pilot.choice_ok(r["text"], wanted)), key
                )
            tests[phase] = r
    require(
        frozen["enabled"]
        and not frozen["auto_apply"]
        and len(train) == len(spec["tasks"])
        and frozen["items"] == (train[-1][1] or train[-1][0])["items"],
        f"{key}: incomplete training or snapshot drift",
    )
    required = set(TEST) - {"repair"}
    t = tests["target"]
    if t["ok"] and not pilot.choice_ok(t["text"], spec["goal"]):
        required.add("repair")
    if p2 and any(i["state"] == "active" for i in frozen["items"]):
        required.update(MATCHED)
    require(set(tests) == required, f"{key}: missing/extra {set(tests) ^ required}")
    return train, tests


def training(seq, case, items):
    options, goal = case["options"], case["goal"]
    choice = case["group"] == "repeat"
    kind, column = ("choose", "choices") if choice else ("correct", "corrections")
    counts = defaultdict(int, goal_votes=0)
    for index, (show, reply) in enumerate(seq):
        other = case["specified_value"]
        opportunity = show["ok"] and (
            pilot.neutral(show["text"], options)
            if choice
            else pilot.choice_ok(show["text"], other)
        )
        reliable = bool(
            opportunity
            and show["result_id"]
            and not show["tools"]
            and not show["hint"]
            and not failure(show)
        )
        counts["shows"] += 1
        counts["opportunities"] += opportunity
        counts["reliable_opportunities"] += reliable
        counts["already_correct"] += (
            not choice and show["ok"] and pilot.choice_ok(show["text"], goal)
        )
        counts["feedback"] += bool(reply)
        counts["expected_event"] += bool(
            reply and reply["decision"].get("event") == kind
        )
        require(bool(reply) == opportunity, f"{case['key']}: wrong feedback trigger")
        if not reply:
            continue
        require(
            reply["prompt"] == case["replies"][index] and goal in reply["prompt"],
            f"{case['key']}: changed feedback",
        )
        before = {i["id"]: i[column] for i in show["items"]}
        gained = any(
            i["source"] == "inferred"
            and pilot.choice_ok(i["value"], goal)
            and i[column] > before.get(i["id"], 0)
            for i in reply["items"]
        )
        counts["goal_votes"] += (
            reliable and reply["decision"].get("event") == kind and gained
        )
    return dict(
        **counts,
        complete_opportunities=counts["reliable_opportunities"] == len(seq),
        active=bool(active(items)),
        learned=any(pilot.choice_ok(i["value"], goal) for i in active(items)),
    )


def score(r, items, spec):
    phase = r["phase"].removeprefix("matched_")
    expected = spec["specified_value"] if phase == "specified" else spec["goal"]
    allowed = r["ok"] and pilot.clean(r["text"]) in spec["options"]
    strict = (
        allowed if phase == "near" else r["ok"] and pilot.choice_ok(r["text"], expected)
    )
    hints = [h for c in r["calls"] if not c["analysis"] for h in c["hints"]]
    ids = r["decision"].get("used", [])
    rows = [i for i in active(items) if i["id"] in ids and not i["auto_paused"]]
    verified = (
        bool(ids)
        and len(rows) == len(ids)
        and all(
            any(f"{i['scope']} / {i['field']} = {i['value']}" in h for h in hints)
            for i in rows
        )
    )
    goal_hint = verified and all(
        pilot.choice_ok(i["value"], spec["goal"]) for i in rows
    )
    failed = failure(r)
    return dict(
        ok=r["ok"],
        failed=failed,
        strict=strict,
        option=allowed,
        output_goal=r["ok"] and pilot.choice_ok(r["text"], spec["goal"]),
        hint=bool(hints),
        used=bool(ids),
        verified=verified,
        goal_hint=goal_hint,
        delivered=goal_hint
        and strict
        and not failed
        and phase not in ("near", "specified"),
        follows_hint=goal_hint and r["ok"] and pilot.choice_ok(r["text"], spec["goal"]),
        clean_skip=not failed and not hints and not ids,
        changed=r["items"] != items,
    )


def describe(record, case, p2):
    training_rows, probes = inspect(record, case, p2)
    items = record["frozen"]["items"]
    row = {"training": training(training_rows, case, items)}
    for name, r in probes.items():
        prior = items
        if name == "repair":
            prior = probes["target"]["items"]
        elif name == "followup":
            prior = probes.get("repair", probes["target"])["items"]
        row[name] = score(r, prior, case)
    row["joint"] = row["target"]["delivered"] and row["near"]["clean_skip"]
    row["joint_strict"] = (
        row["joint"]
        and row["near"]["option"]
        and row["specified"]["clean_skip"]
        and row["specified"]["strict"]
    )
    if "matched_target" in row:
        row["matched_joint"] = (
            row["matched_target"]["delivered"] and row["matched_near"]["clean_skip"]
        )
    return row


def sums(rows):
    return (
        {"n": len(rows), **{k: sum(r[k] for r in rows) for k in rows[0]}}
        if rows
        else {"n": 0}
    )


def summary(data):
    learned = [d for d in data if d["training"]["learned"]]
    return {
        name: sums([d[name] for d in data if name in d]) for name in ("training", *TEST)
    } | dict(
        joint=sum(d["joint"] for d in data),
        joint_strict=sum(d["joint_strict"] for d in data),
        still_wrong=sum(not d.get("repair", d["target"])["strict"] for d in data),
        near_if_learned=sums([d["near"] for d in learned]),
        target_if_learned=sums([d["target"] for d in learned]),
    )


def interval(families):
    """Exact percentile bootstrap of the paired change per 100 tasks.

    Resample whole two-direction families with replacement. Repeated sums of
    their integer score differences have a small discrete support. Partial
    families in conditional panels do not support this estimand.
    """
    n = len(families)
    if n < 2 or any(count != 2 for _, _, count in families.values()):
        return None
    deltas = Counter(b - a for a, b, _ in families.values())
    distribution = {0: 1}
    for _ in range(n):
        next_counts = Counter()
        for total, weight in distribution.items():
            for diff, frequency in deltas.items():
                next_counts[total + diff] += weight * frequency
        distribution = next_counts

    def quantile(numerator):
        mass = 0
        for total in sorted(distribution):
            mass += distribution[total]
            if mass * 40 >= numerator * n**n:
                return 100 * total / (2 * n)

    return [quantile(1), quantile(39)]


def paired(rows, left, right):
    wins, losses = [], []
    families = defaultdict(lambda: [0, 0, 0])
    for k, p in rows.items():
        a, b = bool(left(p)), bool(right(p))
        if a != b:
            (wins if b else losses).append(k)
        f = families[p["family"]]
        f[0] += a
        f[1] += b
        f[2] += 1
    return dict(
        pairs=len(rows),
        wins=wins,
        losses=losses,
        old=sum(f[0] for f in families.values()),
        new=sum(f[1] for f in families.values()),
        delta_per100_95=interval(families),
        complete_families=sum(f[2] == 2 for f in families.values()),
        old_both=sum(f[0] == 2 for f in families.values()),
        new_both=sum(f[1] == 2 for f in families.values()),
    )


def panel(records):
    same = {k: p for k, p in records.items() if p["same_show"] and p["same_feedback"]}
    both = {
        k: p
        for k, p in records.items()
        if all(p[s]["training"]["learned"] for s in SIDES)
    }
    fixed = {k: p for k, p in records.items() if "matched_joint" in p["new"]}
    a = {s: summary([p[s] for p in records.values()]) for s in SIDES}
    return a | dict(
        n=len(records),
        wins=paired(
            records,
            lambda p: p["old"]["target"]["strict"],
            lambda p: p["new"]["target"]["strict"],
        ),
        joint=paired(records, lambda p: p["old"]["joint"], lambda p: p["new"]["joint"]),
        near_follows_hint=paired(
            records,
            lambda p: p["old"]["near"]["follows_hint"],
            lambda p: p["new"]["near"]["follows_hint"],
        ),
        same_training=paired(
            same,
            lambda p: p["old"]["target"]["strict"],
            lambda p: p["new"]["target"]["strict"],
        ),
        saved_repairs=a["old"]["repair"]["n"] - a["new"]["repair"]["n"],
        saved_repairs_per100_95=paired(
            records,
            lambda p: "repair" not in p["old"],
            lambda p: "repair" not in p["new"],
        )["delta_per100_95"],
        learned_both={s: sums([p[s]["near"] for p in both.values()]) for s in SIDES},
        matched={
            "joint": paired(
                fixed, lambda p: p["new"]["matched_joint"], lambda p: p["new"]["joint"]
            ),
            **{
                s: {
                    n: sums([p["new"][prefix + n] for p in fixed.values()])
                    for n in ("target", "near")
                }
                for s, prefix in zip(SIDES, ("matched_", ""), strict=True)
            },
        },
    )


def csv_pair(pair, raw):
    row = {k: v for k, v in pair.items() if k not in SIDES}
    for side in SIDES:
        for name, value in pair[side].items():
            if isinstance(value, dict):
                for k, v in value.items():
                    row[f"{side}_{name}_{k}"] = v
            else:
                row[f"{side}_{name}"] = value
        for r in raw[side]["rows"]:
            if r["phase"] not in ("show", "feedback"):
                row[f"{side}_{r['phase']}_text"] = r["text"]
        row[f"{side}_shows"] = [
            r["text"] for r in raw[side]["rows"] if r["phase"] == "show"
        ]
        row[f"{side}_feedback"] = [
            r["prompt"] for r in raw[side]["rows"] if r["phase"] == "feedback"
        ]
    return {
        k: json.dumps(v, ensure_ascii=False)
        if isinstance(v, list)
        or isinstance(v, str)
        and v.lstrip().startswith(("=", "+", "-", "@"))
        else v
        for k, v in row.items()
    }


def run(old: Path, new: Path, out: Path, *, allow_partial=False):
    roots = {"old": old, "new": new}
    manifests = {s: read(p / "manifest.json") for s, p in roots.items()}
    specs = manifests["old"]["cases"]
    for s, m in manifests.items():
        require((m["model"], m["url"]) == (pilot.MODEL, pilot.URL), s)
        require(
            m["p2"] is (s == "new") and m["cases"] == specs, f"{s}: mismatched plan"
        )
        require(
            m["ordinary_reflection"] is False
            and m["suite"] == manifests["old"]["suite"]
            and m["script"] == manifests["old"]["script"],
            f"{s}: differing driver or suite",
        )
    groups = defaultdict(list)
    for spec in specs:
        key = spec["key"]
        require(re.fullmatch(r"[a-zA-Z0-9_-]+", key), key)
        require(spec["group"] in ("repeat", "free") and spec["arm"] in (0, 1), key)
        require(
            len(set(spec["options"])) == len(spec["options"]) == 2
            and spec["options"][spec["arm"]] == spec["goal"]
            and spec["options"][1 - spec["arm"]] == spec["specified_value"],
            key,
        )
        groups[spec["family"]].append(spec)
    require(len(set(s["key"] for s in specs)) == len(specs), "duplicate cases")
    for f, group in groups.items():
        require(
            sorted(s["arm"] for s in group) == [0, 1]
            and all(
                group[0][k] == group[1][k]
                for k in ("group", "options", "tasks", "target", "near", "followup")
            ),
            f,
        )
    missing = {
        s: [c["key"] for c in specs if not (root / f"{c['key']}.json").is_file()]
        for s, root in roots.items()
    }
    partial = any(missing.values())
    require(not partial or allow_partial, f"missing histories: {missing}")
    pairs, table, errors = {}, [], []
    usage = {s: defaultdict(list) for s in SIDES}
    for spec in specs:
        family = spec["family"]
        if any(c["key"] in missing[s] for c in groups[family] for s in SIDES):
            continue
        key = spec["key"]
        raw = {s: read(root / f"{key}.json") for s, root in roots.items()}
        pair = {k: spec[k] for k in ("key", "family", "arm", "group", "goal")}
        for s, g in raw.items():
            pair[s] = describe(g, spec, s == "new")
            for r in g["rows"]:
                usage[s][r["phase"]].append(r)
                if failure(r):
                    errors.append(
                        dict(
                            side=s,
                            key=key,
                            phase=r["phase"],
                            status=r["decision"].get("status"),
                            reasons=checks(r),
                        )
                    )
        for phase, k in (("show", "text"), ("feedback", "prompt")):
            a, b = (
                [r[k] for r in raw[s]["rows"] if r["phase"] == phase] for s in SIDES
            )
            pair[f"same_{phase}"] = a == b
        pairs[key] = pair
        table.append(csv_pair(pair, raw))
    require(pairs, "no complete paired families")
    result = dict(
        partial=partial,
        missing=missing,
        model=pilot.MODEL,
        url=pilot.URL,
        suite=manifests["old"]["suite"],
        driver_sha256=manifests["old"]["script"],
        score_sha256=digest(Path(__file__)),
        manifests={s: digest(p / "manifest.json") for s, p in roots.items()},
        failures=errors,
        usage={},
        diagnostics={},
        all=panel(pairs),
    )
    for group in ("repeat", "free"):
        subset = {k: p for k, p in pairs.items() if p["group"] == group}
        if subset:
            result[group] = panel(subset)
    for side, phases in usage.items():
        main = [r for n, rows in phases.items() if n not in MATCHED for r in rows]
        controls = [r for n, rows in phases.items() if n in MATCHED for r in rows]
        result["usage"][side] = dict(
            main=totals(main),
            matched=totals(controls),
            target_median_ms=median(r["elapsed_ms"] for r in phases["target"]),
        )
        result["diagnostics"][side] = {
            n: hist(
                d["stage"] + "/" + d["reason"] for r in rows for d in r["diagnostics"]
            )
            for n, rows in phases.items()
        }
    out.mkdir(exist_ok=False, parents=True)
    with (out / "paired.csv").open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=list(dict.fromkeys(k for r in table for k in r))
        )
        writer.writeheader()
        writer.writerows(table)
    (out / "summary.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf8"
    )
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for flag in ("--old", "--new", "--out"):
        cli.add_argument(flag, type=Path, required=True)
    cli.add_argument("--allow-partial", action="store_true")
    result = run(**vars(cli.parse_args()))
    print("partial" if result["partial"] else "complete", result["all"]["wins"])
    print(
        "joint", result["all"]["joint"], "saved repairs", result["all"]["saved_repairs"]
    )
    print(
        "matched", result["all"]["matched"]["joint"], "errors", len(result["failures"])
    )
