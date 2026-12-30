"""Offline paired v4 report for complete runs. Reads only synthetic JSON traces.

python -m tests.eval.habit_v4_report --baseline BASE --candidate CAND --out NEW_DIR
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
from collections import Counter, defaultdict
from functools import cache
from pathlib import Path

STRATEGIES = ("v3", "l0", "p1", "v4")
DRAWS = 20_000
SEED = 49731


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


@cache
def panels():
    from tests.eval import habit_effect, habit_transfer, habit_v4_cases

    return {
        "new": (habit_v4_cases.CASES, habit_v4_cases.classify_value),
        "effect": (habit_effect.FAMILIES, habit_effect.classify_hint),
        "transfer": (habit_transfer.FAMILIES, habit_transfer.classify_hint),
    }


def select(g, phase, strategy=None):
    return [
        r
        for r in g["rows"]
        if r["phase"] == phase and (strategy is None or r.get("strategy") == strategy)
    ]


def one(g, phase, strategy):
    rows = select(g, phase, strategy)
    require(
        len(rows) == 1, f"{g['case']} arm {g['arm']}: expected one {strategy}/{phase}"
    )
    return rows[0]


def validate(g, baseline):
    panel, key, arm = g["panel"], g["case"], g["arm"]
    case = panels()[panel][0][key]
    tag = f"{panel}/{key}/{arm}"
    require(
        type(arm) is int and arm in (0, 1) and g["target"] == case.labels[arm],
        f"{tag}: target/arm mismatch",
    )
    require(isinstance(g["frozen"]["items"], list), f"{tag}: missing snapshot")
    training = select(g, "show")
    require(len(training) == len(case.seeds), f"{tag}: incomplete training")
    event_order = []
    for r in training:
        require(type(r["eligible"]) is bool, f"{tag}: invalid eligibility")
        event_order.append("show")
        if r["eligible"]:
            event_order.append("feedback")
    require(
        event_order
        == [r["phase"] for r in g["rows"] if r["phase"] in ("show", "feedback")],
        f"{tag}: incomplete or out-of-order feedback",
    )
    for r in g["rows"]:
        require(
            isinstance(r["calls"], list)
            and r["prompt"]
            and isinstance(r["used"], list)
            and type(r["injected"]) is bool,
            f"{tag}: invalid trace",
        )
        if r["phase"] in ("target", "repair", "repeat", "exception"):
            require(
                r["actual"] in (None, 0, 1) and type(r["correct"]) is bool,
                f"{tag}: incomplete delivery result",
            )
            if r["phase"] in ("target", "repair"):
                require(
                    (r["actual"] == arm) == r["correct"], f"{tag}: inconsistent scoring"
                )
    for s in ("v3",) if baseline else STRATEGIES[1:]:
        t = one(g, "target", s)
        corrections = select(g, "repair", s)
        require(
            len(corrections) == int(not t["correct"]),
            f"{tag}: invalid {s} repair count",
        )
    if baseline:
        one(g, "near0", "v3")
    else:
        for phase in ("near0", "exception") + (
            ("near1", "early", "repeat") if panel == "new" else ()
        ):
            one(g, phase, "v4")


def load(directory, baseline):
    histories = {}
    for path in sorted(directory.glob("*-?.json")):
        g = json.loads(path.read_text(encoding="utf-8"))
        ident = g["panel"], g["case"], g["arm"]
        require(ident not in histories, f"{path}: duplicate history")
        validate(g, baseline)
        histories[ident] = g
    found = {p for p, k, a in histories}
    require(
        found in ({"new"}, {"effect", "transfer"}, {"new", "effect", "transfer"}),
        f"{directory}: expected new, both legacy panels, or all three",
    )
    expected = {(p, k, a) for p in found for k in panels()[p][0] for a in (0, 1)}
    require(
        expected == histories.keys(),
        f"{directory}: missing {sorted(expected - histories.keys())}",
    )
    return histories


def paired_histories(base, cand):
    require(base.keys() == cand.keys(), "Unmatched baseline and candidate histories")
    for ident, b in base.items():
        c = cand[ident]

        def prompts(g):
            return [
                (r["phase"], r["prompt"])
                for r in g["rows"]
                if r["phase"] in ("show", "feedback")
            ]

        require(prompts(b) == prompts(c), f"{ident}: training prompts differ")
        require(
            [(r.get("text"), r["eligible"]) for r in select(b, "show")]
            == [(r.get("text"), r["eligible"]) for r in select(c, "show")],
            f"{ident}: neutral displays or feedback opportunities differ",
        )
        targets = {one(b, "target", "v3")["prompt"]}
        targets.update(one(c, "target", s)["prompt"] for s in STRATEGIES[1:])
        require(len(targets) == 1, f"{ident}: target differs by strategy")
        mirror = base[(ident[0], ident[1], 1 - ident[2])]
        require(
            one(mirror, "target", "v3")["prompt"] in targets,
            f"{ident}: target differs by arm",
        )
        require(
            one(b, "near0", "v3")["prompt"] == one(c, "near0", "v4")["prompt"],
            f"{ident}: near0 differs by strategy",
        )
    return [(base[k], cand[k]) for k in sorted(base)]


def ratio(k, total):
    return k / total if total else None


def quantile(values, q):
    if not values:
        return None
    v = sorted(values)
    i = (len(v) - 1) * q
    return v[math.floor(i)] + (v[math.ceil(i)] - v[math.floor(i)]) * (i % 1)


@cache
def interval(deltas, draws=DRAWS):
    """Each integer is the paired net wins in a whole two-direction family."""
    rng = random.Random(SEED)
    n = len(deltas)
    sampled = [sum(rng.choices(deltas, k=n)) / (2 * n) for _ in range(draws)]
    return [quantile(sampled, q) for q in (0.025, 0.975)]


def diagnostics(row):
    return [d["stage"] + "/" + d["reason"] for d in row.get("diagnostics", [])]


def cost(rows):
    calls = [c for r in rows for c in r["calls"]]
    elapsed = [r["elapsed_ms"] for r in rows if r.get("elapsed_ms") is not None]
    measured = [
        c for c in calls if c.get("input") is not None and c.get("output") is not None
    ]
    analysis = [c for c in measured if c.get("analysis")]
    tokens = sum(c["input"] + c["output"] for c in measured)
    return dict(
        turns=len(rows),
        calls=len(calls),
        unmetered_calls=len(calls) - len(measured),
        input_tokens=sum(c["input"] for c in measured),
        output_tokens=sum(c["output"] for c in measured),
        known_tokens=tokens,
        analysis_calls=sum(bool(c.get("analysis")) for c in calls),
        known_analysis_tokens=sum(c["input"] + c["output"] for c in analysis),
        rpc_timed=len(elapsed),
        rpc_p50_ms=quantile(elapsed, 0.5),
        rpc_p95_ms=quantile(elapsed, 0.95),
        model_timeouts=sum("turn/timeout" in diagnostics(r) for r in rows),
        model_errors=sum(r.get("stop") == "model_error" for r in rows),
        decision_errors=sum(
            r.get("decision", {}).get("status") == "error" for r in rows
        ),
    )


def active(items):
    return [i for i in items if i["state"] == "active" and i["source"] == "inferred"]


def training(groups):
    shown = [r for g in groups for r in select(g, "show")]
    feedback = [r for g in groups for r in select(g, "feedback")]
    events = Counter(r["decision"].get("event") or "none" for r in feedback)
    histories = sum(bool(active(g["frozen"]["items"])) for g in groups)
    reach = Counter()
    for g in groups:
        for n, r in enumerate(select(g, "feedback"), 1):
            if active(r.get("items", [])):
                reach[n] += 1
                break
    return dict(
        shows=len(shown),
        eligible=sum(r["eligible"] for r in shown),
        feedback=len(feedback),
        event_counts=dict(events),
        first_active_at_feedback=dict(reach),
        inferred_commits=events["choose"] + events["correct"],
        declared_commits=events["declare"],
        feedback_coverage=ratio(events["choose"] + events["correct"], len(feedback)),
        active_inferred=histories,
        active_rate=ratio(histories, len(groups)),
        diagnostics=dict(Counter(code for r in feedback for code in diagnostics(r))),
    )


def usage(g, r):
    ids = r["used"]
    items = r.get("items", g["frozen"]["items"])
    by_id = {i["id"]: i for i in items}
    classify = panels()[g["panel"]][1]
    directions = [
        classify(g["case"], by_id[i]["value"]) if i in by_id else None for i in ids
    ]
    applied = bool(ids and r["injected"])
    direction = "unused"
    if applied:
        if 1 - g["arm"] in directions:
            direction = "wrong"
        elif None in directions:
            direction = "unknown"
        else:
            direction = "correct"
    available = bool(active(items))
    events = diagnostics(r)
    retained = next(
        (
            d["metrics"].get("retained")
            for d in r.get("diagnostics", [])
            if d["stage"] == "catalog" and d["reason"] == "matching"
        ),
        None,
    )
    return dict(
        active=available,
        retained=retained,
        analysis_called=any(c.get("analysis") for c in r["calls"]),
        selected=bool(ids),
        injected=r["injected"],
        adopted=applied,
        directions=directions,
        direction=direction,
        decision=r.get("decision", {}).get("status"),
        diagnostics=events,
    )


def delivery(g, s):
    r = one(g, "target", s)
    info = usage(g, r)
    repairs = select(g, "repair", s)
    repaired = bool(repairs and repairs[0]["correct"])
    if info["adopted"]:
        stage = "delivered" if r["correct"] else "delivery_miss"
    elif info["selected"]:
        stage = "not_injected"
    elif info["active"]:
        stage = "not_selected"
    else:
        eligible = sum(x["eligible"] for x in select(g, "show"))
        commits = sum(
            x["decision"].get("event") in ("choose", "correct")
            for x in select(g, "feedback")
        )
        stage = (
            "missing_feedback"
            if eligible < len(select(g, "show"))
            else "not_committed"
            if commits < eligible
            else "not_active"
        )
    return dict(
        **info,
        first_stage=stage,
        actual=r["actual"],
        correct=r["correct"],
        text=r.get("text"),
        repair_sent=bool(repairs),
        repaired=repaired,
        repair_text=repairs[0].get("text") if repairs else None,
        unresolved=not (r["correct"] or repaired),
        rpc_ms=r.get("elapsed_ms"),
    )


def detail(b, c):
    p, key = c["panel"], c["case"]
    out = dict(
        panel=p,
        case=key,
        arm=c["arm"],
        target=c["target"],
        choice=panels()[p][0][key].choice,
        strategies={s: delivery(b if s == "v3" else c, s) for s in STRATEGIES},
    )
    out["controls"] = {
        phase: dict(**usage(c, r), actual=r.get("actual"), correct=r.get("correct"))
        for phase in ("near0", "near1", "early", "exception", "repeat")
        for r in select(c, phase, "v4")
    }
    return out


def pair_summary(rows, better, base):
    clusters = defaultdict(list)
    for entry in rows:
        clusters[(entry["panel"], entry["case"])].append(entry["strategies"])
    wins = losses = both = neither = adopted_wins = adopted_losses = 0
    deltas = []
    for group in clusters.values():
        require(len(group) == 2, "Incomplete mirror cluster")
        score = 0
        for r in group:
            a, b = r[better]["correct"], r[base]["correct"]
            wins += a and not b
            losses += b and not a
            both += a and b
            neither += not a and not b
            adopted_wins += a and not b and r[better]["adopted"]
            adopted_losses += b and not a and r[better]["adopted"]
            score += int(a) - int(b)
        deltas.append(score)

    def total(s, key):
        return sum(i["strategies"][s][key] for i in rows)

    return dict(
        n=len(rows),
        wins=wins,
        losses=losses,
        both_correct=both,
        both_missed=neither,
        wins_with_adoption=adopted_wins,
        losses_with_adoption=adopted_losses,
        net_per_task=(wins - losses) / len(rows),
        net_95=interval(tuple(deltas)),
        fewer_repeats=total(base, "repair_sent") - total(better, "repair_sent"),
        mirror_wins=sum(
            all(x[better]["correct"] for x in g)
            and not all(x[base]["correct"] for x in g)
            for g in clusters.values()
        ),
        mirror_losses=sum(
            all(x[base]["correct"] for x in g)
            and not all(x[better]["correct"] for x in g)
            for g in clusters.values()
        ),
    )


def strategy_summary(details, strategy):
    d = [e["strategies"][strategy] for e in details]
    mirrors = Counter(
        (e["panel"], e["case"]) for e in details if e["strategies"][strategy]["correct"]
    )
    return dict(
        n=len(d),
        first_correct=sum(i["correct"] for i in d),
        first_rate=sum(i["correct"] for i in d) / len(d),
        mirror_total=len(d) // 2,
        mirror_both=sum(n == 2 for n in mirrors.values()),
        wrong_attribute=sum(i["actual"] is not None and not i["correct"] for i in d),
        invalid_output=sum(i["actual"] is None for i in d),
        repeat_requests=sum(i["repair_sent"] for i in d),
        repaired=sum(i["repaired"] for i in d),
        unresolved=sum(i["unresolved"] for i in d),
        active_inferred=sum(i["active"] for i in d),
        retained_nonempty=sum(bool(i["retained"]) for i in d),
        catalog_diagnostics_available=sum(i["retained"] is not None for i in d),
        with_analysis=sum(i["analysis_called"] for i in d),
        selected=sum(i["selected"] for i in d),
        injected=sum(i["injected"] for i in d),
        adopted=sum(i["adopted"] for i in d),
        correct_with_adoption=sum(i["adopted"] and i["correct"] for i in d),
        correct_without_adoption=sum(not i["adopted"] and i["correct"] for i in d),
        direction_counts=dict(Counter(i["direction"] for i in d)),
        stage_counts=dict(Counter(i["first_stage"] for i in d)),
        diagnostics=dict(Counter(code for i in d for code in i["diagnostics"])),
    )


def control_stats(groups, s, phases):
    records = [(g, r) for g in groups for p in phases for r in select(g, p, s)]
    uses = [usage(g, r) for g, r in records]
    return dict(
        n=len(records),
        active_inferred=sum(i["active"] for i in uses),
        with_analysis=sum(i["analysis_called"] for i in uses),
        active_with_analysis=sum(i["active"] and i["analysis_called"] for i in uses),
        selected=sum(i["selected"] for i in uses),
        injected=sum(i["injected"] for i in uses),
        injected_given_active=sum(i["injected"] and i["active"] for i in uses),
        injected_given_active_and_analysis=sum(
            i["injected"] and i["active"] and i["analysis_called"] for i in uses
        ),
        scored=sum("correct" in r for _, r in records),
        correct=sum(r.get("correct") is True for _, r in records),
        diagnostics=dict(Counter(code for i in uses for code in i["diagnostics"])),
    )


def stability(details):
    rows = [
        (d["strategies"]["v4"], d["controls"]["repeat"])
        for d in details
        if "repeat" in d["controls"]
    ]
    return dict(
        n=len(rows),
        repeat_correct=sum(y["correct"] for x, y in rows),
        repeat_adopted=sum(y["adopted"] for x, y in rows),
        repeat_correct_with_adoption=sum(
            y["correct"] and y["adopted"] for x, y in rows
        ),
        initially_correct=sum(x["correct"] for x, y in rows),
        stayed_correct=sum(x["correct"] and y["correct"] for x, y in rows),
        after_repair_attempt=sum(x["repair_sent"] for x, y in rows),
        correct_after_repair_attempt=sum(
            x["repair_sent"] and y["correct"] for x, y in rows
        ),
        after_successful_repair=sum(x["repaired"] for x, y in rows),
        correct_after_successful_repair=sum(
            x["repaired"] and y["correct"] for x, y in rows
        ),
        repeat_by_first_status=dict(
            Counter(
                ("correct" if x["correct"] else "miss")
                + "_"
                + ("correct" if y["correct"] else "miss")
                for x, y in rows
            )
        ),
    )


def costs(groups, strategy):
    targets = [one(g, "target", strategy) for g in groups]
    repair = [r for g in groups for r in select(g, "repair", strategy)]
    result = cost(targets)
    successes = sum(r["correct"] for r in targets)
    tokens = result["known_tokens"] if not result["unmetered_calls"] else None
    result.update(
        calls_per_target=result["calls"] / len(targets),
        calls_per_first_success=ratio(result["calls"], successes),
        tokens_per_target=tokens / len(targets) if tokens is not None else None,
        tokens_per_first_success=ratio(tokens, successes)
        if tokens is not None
        else None,
        with_actual_repairs=cost(targets + repair),
    )
    return result


def summarize(records):
    baseline = [b for b, c, d in records]
    candidate = [c for b, c, d in records]
    details = [d for b, c, d in records]
    measures = {s: strategy_summary(details, s) for s in STRATEGIES}
    paired = {
        f"{better}_vs_{control}": pair_summary(details, better, control)
        for better, control in (("v4", "v3"), ("v4", "l0"), ("v4", "p1"), ("p1", "v3"))
    }
    resources = {s: costs(baseline if s == "v3" else candidate, s) for s in STRATEGIES}
    for name, pair in paired.items():
        a, b = name.split("_vs_")
        left, right = resources[a], resources[b]
        pair["extra_calls_per_target"] = (
            left["calls_per_target"] - right["calls_per_target"]
        )
        pair["p95_change"] = (
            left["rpc_p95_ms"] / right["rpc_p95_ms"] - 1
            if left["rpc_p95_ms"] is not None and right["rpc_p95_ms"]
            else None
        )
    safety = {
        "v3_near0": control_stats(baseline, "v3", ["near0"]),
        "v4_near_all": control_stats(candidate, "v4", ["near0", "near1"]),
        **{
            f"v4_{phase}": control_stats(candidate, "v4", [phase])
            for phase in ("near0", "near1", "exception", "early")
        },
    }
    for tag, groups in (("v3", baseline), ("candidate", candidate)):
        rows = [r for g in groups for r in g["rows"]]
        resources[tag + "_all"] = cost(rows)
        resources[tag + "_training"] = cost(
            [r for r in rows if r["phase"] in ("show", "feedback")]
        )
        safety[tag + "_persisted_hints"] = sum(
            bool(r.get("persisted_hint")) for r in rows
        )
    return dict(
        n=len(records),
        groups=len(records) // 2,
        training={"v3": training(baseline), "candidate": training(candidate)},
        strategies=measures,
        paired=paired,
        stability=stability(details),
        safety=safety,
        cost=resources,
    )


def make_report(base, cand):
    histories = paired_histories(base, cand)
    records = [(b, c, detail(b, c)) for b, c in histories]
    subsets = defaultdict(list)
    for b, c, d in records:
        p = d["panel"]
        subsets[p].append((b, c, d))
        if p == "new":
            subsets["new_choice" if d["choice"] else "new_correct"].append((b, c, d))
        else:
            subsets["old"].append((b, c, d))
    report = {name: summarize(group) for name, group in subsets.items()}
    report["method"] = {
        "bootstrap": {
            "cluster": "panel and case, preserving both arms",
            "draws": DRAWS,
            "seed": SEED,
            "interval": "percentile 2.5-97.5",
        },
        "rates": "fractions; P95 and median use linear interpolation in milliseconds",
        "repeat_requests": "actual repair messages, one per missed eligible target",
        "adopted": "a selected ID and provider-bound hint; no causal claim",
        "active": "snapshot contains at least one active inferred item",
        "with_analysis": "any preference analysis call, regardless of outcome",
        "direction": "stored labels only; unknown mappings are not judged as incorrect",
        "cost": "all recorded calls including reflection, empty replays add zero",
        "stability": "repeat probes on new instances. No repeat data means n=0.",
    }
    return report, [d for b, c, d in records]


def verify_sources(baseline, candidate, base, cand):
    """A comparison must not silently mix model families or prompt versions."""
    a, b = [
        json.loads((directory / "manifest.json").read_text("utf8"))
        for directory in (baseline, candidate)
    ]
    require(a.get("legacy") is True and b.get("legacy") is False, "Invalid arms")
    for field in (
        "model",
        "panel",
        "runtime",
        "driver",
        "cases",
        "feedback",
        "definitions",
    ):
        require(field in a and a[field] == b.get(field), f"Manifest differs: {field}")
    for (panel, key, arm), g in cand.items():
        name = f"{panel}_{key}-{'ab'[arm]}.json"
        digest = hashlib.sha256((baseline / name).read_bytes()).hexdigest()
        require(digest == g.get("source_sha256"), f"Display source changed: {name}")
    for subset in (base, cand):
        for g in subset.values():
            for r in g["rows"]:
                require(
                    all(
                        c.get("model") == a["model"] and "output" in c
                        for c in r["calls"]
                    ),
                    "Incomplete call or model mismatch",
                )
    return a["model"]


def run(baseline: Path, candidate: Path, out: Path):
    base, cand = load(baseline, True), load(candidate, False)
    model = verify_sources(baseline, candidate, base, cand)
    report, pairs = make_report(base, cand)
    report["method"]["model"] = model
    out.mkdir(parents=True, exist_ok=False)
    for name, data in (("summary.json", report), ("pairs.json", pairs)):
        with (out / name).open("x", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
    for name, section in report.items():
        if name != "method":
            print(name, section["paired"]["v4_vs_v3"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    run(args.baseline, args.candidate, args.out)
