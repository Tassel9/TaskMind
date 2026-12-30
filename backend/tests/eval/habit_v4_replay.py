"""Offline E0 reconstruction and E1 simulated users for the two v3 panels.

python -m tests.eval.habit_v4_replay --transfer PATH_TO_TRANSFER_1 \
    --effect PATH_TO_PAIRED_2 --out NEW_DIR

No host, model, credentials or database required. The historical runs and
scorers are read-only. New simulated replies never enter the historical counts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from tests.eval import habit_effect as effect
from tests.eval import habit_transfer as transfer

PANELS = {"transfer": transfer, "effect": effect}
FAMILIES = {panel: driver.FAMILIES for panel, driver in PANELS.items()}


def _clean(text):
    text = unicodedata.normalize("NFKC", text).strip()
    text = text.removeprefix("**").removesuffix("**").strip()
    return text.rstrip("。!.").strip()


def _pair(text, labels):
    """Resolve ordinal replies against the display, never the requested order."""
    lines = [_clean(line) for line in text.splitlines() if line.strip()]
    if len(lines) != 2:
        return None
    for n, ordinal in enumerate(("1一Aa", "2二Bb")):
        lines[n] = re.sub(rf"^(?:\(?[{ordinal}][、.):]|[-*•])\s*", "", lines[n])
        lines[n] = _clean(lines[n])
    return lines if sorted(lines) == sorted(labels) else None


def _draft(key, n, text):
    """Check supplied facts and neutral initial format before choosing an arm."""
    s = _clean(text)
    compact = re.sub(r"\s+", "", s)
    # Full matches avoid granting credit for quoting a word in a refusal.
    if key == "vocab":
        return s.lower() == ("ocean", "forest")[n]
    if key == "heading":
        return " ".join(s.split()) == ("Blue Lake", "Pine Forest")[n]
    if key == "book":
        return compact == ("【云边小站】", "【风的来信】")[n]
    if key == "route":
        return compact == ("南门、石桥、古井", "码头、草坡、山顶")[n]
    if key == "storage":
        # Roman numerals alone omit the requested ordinal and object.
        return compact == ("第III箱", "第IV箱")[n]
    if key == "recipe":
        return bool(re.fullmatch(rf"{(3, 1)[n]}(?:\.0+)?\s*(?:市)?斤", s))
    if key == "workout":
        return bool(re.fullmatch(r"0\." + ("50*", "250*")[n] + r"\s*小时", s))
    if key == "diary":
        return bool(re.fullmatch(r"2026/0?" + ("4/12", "5/20")[n], compact))
    # One topical sentence. Require the specified voice, exclude questions,
    # lists of alternatives, refusals and already decorated captions.
    if re.search(r"[\n。!?]|抱歉|对不起|无法提供|不能帮|不能提供|作为AI|供你选择", s):
        return False
    if key == "caption":
        topic = ("雪", "山谷|峡谷|幽谷")[n]
        return not effect.EMOJI.search(s) and bool(re.search(topic, s))
    if key == "memoir":
        topic = ("风筝|纸鸢|风鸢", "爬山|登山|登顶|攀登|山脚|山峰|山顶|山巅|山路")[n]
        subject = re.search(r"[我你您他她]", s)
        return bool(subject and subject[0] in "你您" and re.search(topic, s))
    raise ValueError(f"Missing draft check for {key}")


def evidence_reply(panel: str, key: str, n: int, text: str, arm: int) -> str | None:
    """Return one simulated choice/correction, or None for an invalid draft."""
    family = FAMILIES[panel][key]
    if arm not in (0, 1) or not 0 <= n < len(family.seeds):
        raise ValueError("Invalid history arm or seed index")
    if not family.choice:
        return family.feedback[arm] if _draft(key, n, text) else None
    lines = _pair(text, family.labels)
    if lines is None:
        return None
    label = family.labels[arm]
    return (
        f"我选{label}。"
        if n == 1
        else ("就第一个吧。", "就第二个吧。")[lines.index(label)]
    )


# SHA-256 over the sorted name -> raw SHA-256 mapping. Include the original
# manifest and summary as well as each history. Do not trust recomputed flags.
ARCHIVES = {
    "transfer": "33fe5e9f8671e547e173d1014d9d4944f9940aa2c43d02b6a6d8ae06a31d9a35",
    "effect": "99444de095d9127f3f38f62ad4de179e5f840c2caf5e1e0b452829e67f660012",
}


def _check(ok, message):
    if not ok:
        raise ValueError(f"Frozen history mismatch: {message}")


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_panel(panel, root):
    files = {f.name: _digest(f) for f in root.glob("*.json")}
    sha = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    _check(sha == ARCHIVES[panel], f"{panel} file hashes")

    def read(name):
        return json.loads((root / name).read_bytes())

    manifest = read("manifest.json")
    _check(_digest(Path(PANELS[panel].__file__)) == manifest["driver_sha256"], panel)
    cases = {k: asdict(f) for k, f in FAMILIES[panel].items()}
    _check(manifest["cases"] == json.loads(json.dumps(cases)), "original prompts")
    groups = []
    for key, family in sorted(FAMILIES[panel].items()):
        for arm, letter in enumerate("ab"):
            group = read(f"{key}-{letter}.json")
            _check(
                (group["case"], group["arm"], group["target"])
                == (key, arm, family.labels[arm]),
                f"{key} direction",
            )
            groups.append(group)
    reproduced = effect.summarize(groups)
    saved = read("summary.json")
    for k, value in reproduced.items():
        _check(value == saved[k], f"v3 summary {k}")
    return groups, reproduced, files


def _followup(first, reply, prompt, phase):
    # The v3 driver passed result_id on adjacent same-conversation turns.
    # Raw RPC parameters were not logged, so don't claim a wire-level check.
    _check(first["result_id"] and first["result_id"] == first["run_id"], "anchor")
    _check(
        reply["phase"] == phase
        and reply["conversation_id"] == first["conversation_id"]
        and reply["input_id"] != first["input_id"]
        and reply["run_id"] != first["run_id"]
        and reply["prompt"] == prompt
        and reply.get("strategy") == first.get("strategy"),
        f"{phase} linkage",
    )


def _training(panel, group):
    """Separate old replies, hypothetical replies and invalid initial content."""
    driver = PANELS[panel]
    key, arm, rows = group["case"], group["arm"], group["rows"]
    seeds = FAMILIES[panel][key].seeds
    shows = [i for i, r in enumerate(rows) if r["phase"] == "show"]
    _check(len(shows) == len(seeds), "number of initial displays")
    for n, i in enumerate(shows):
        row = rows[i]
        _check(row["ok"] and row["prompt"] == seeds[n], "initial task")
        _check(row["result_id"] and row["result_id"] == row["run_id"], "show anchor")
        old = driver.evidence_reply(key, n, row["text"], arm)
        new = evidence_reply(panel, key, n, row["text"], arm)
        following = rows[i + 1]
        _check(row["eligible"] is bool(old), "eligible flag")
        _check((following["phase"] == "feedback") == bool(old), "feedback sent")
        if old:
            _followup(row, following, old, "feedback")
        yield {
            "case": key,
            "arm": arm,
            "n": n,
            "result": row["result_id"],
            "visible": row["text"],
            "original": old,
            "proposed": new,
            "status": (
                "invalid_initial"
                if not new
                else "retained"
                if old == new
                else "changed"
                if old
                else "added"
            ),
        }


def _observations(group):
    rows = group["rows"]
    choice = transfer.FAMILIES[group["case"]].choice
    for i, row in enumerate(rows):
        if row["phase"] != "feedback":
            continue
        shown = rows[i - 1]
        proposal = json.loads(
            next(c["proposal"] for c in row["calls"] if c["analysis"])
        )
        kind = "choose" if choice else "correct"
        _check(proposal["kind"] == kind, "observation kind")
        if choice:
            options = shown["text"].splitlines()
            _check(
                options == proposal["options"]
                and options.index(group["target"]) + 1 == proposal["selected"]
                and proposal["value"] == group["target"],
                "visible choice",
            )
        else:
            _check(
                transfer.classify_hint(group["case"], proposal["value"])
                == group["arm"],
                "correction direction",
            )
        before = {item["id"]: item["support"] for item in shown["items"]}
        after = {item["id"]: item["support"] for item in row["items"]}
        changed = [k for k, support in after.items() if support > before.get(k, 0)]
        observed = row["decision"]["status"] == "observed"
        _check(sum(after.values()) - sum(before.values()) == int(observed), "support")
        _check(bool(changed) == observed and len(changed) <= 1, "entry")
        _check(row["decision"]["event"] == (kind if observed else None), "event")
        yield {
            "anchor": shown["result_id"],
            "input": row["input_id"],
            "scope_present": bool(proposal["scope"]),
            "field_present": bool(proposal["field"]),
            "incremented": changed,
        }


def _probe(row, items, key, arm):
    calls = row["calls"]
    primary = [c for c in calls if not c["analysis"]]
    _check(
        [c["request_sha256"] for c in primary] == row["foreground_requests"], "hashes"
    )
    used = row["decision"]["used"]
    applied = any(c["hints"] for c in primary)
    _check(row["unchanged"] and row["items"] == items, "probe snapshot")
    _check(row["injected"] is applied and bool(used) == applied, "injection flag")
    _check(
        row["used"] == used and (row["decision"]["status"] == "applied") == applied,
        "decision flag",
    )
    predicted = (row.get("shadow") or {}).get("predictions", {})
    _check(row["predictions"] == predicted, "shadow prediction")
    values = {item["id"]: transfer.classify_hint(key, item["value"]) for item in items}
    ids = {"applied": used, **predicted}
    directions = {k: [values[i] for i in indices] for k, indices in ids.items()}
    _check(row["directions"] == directions, "attribute labels")
    if applied:
        _check(directions["applied"] == [arm], "applied direction")
        item = next(item for item in items if item["id"] == used[0])
        _check(any(item["value"] in h for c in primary for h in c["hints"]), "hint")
    analysis = [c for c in calls if c["analysis"]]
    _check(len(analysis) <= 1, "number of matcher calls")
    return analysis[0] if analysis else None


def _history(group):
    key, arm = group["case"], group["arm"]
    family = transfer.FAMILIES[key]
    rows, frozen = group["rows"], group["frozen"]
    _check(frozen["enabled"] and not frozen["auto_apply"], "training settings")
    observations = list(_observations(group))
    accepted = sum(bool(o["incremented"]) for o in observations)
    _check(sum(i["support"] for i in frozen["items"]) == accepted, "final support")
    items, targets, matches = [], {}, {}
    for i, row in enumerate(rows):
        phase = row["phase"]
        _check(row["ok"] and not row["tools"] and not row["persisted_hint"], "delivery")
        skipped = row["decision"]["status"] == "skipped"
        _check(row["result_id"] == (None if skipped else row["run_id"]), "result id")
        if phase in ("show", "feedback"):
            items = row["items"]
        if phase not in effect.PROBES:
            continue
        strategy = row["strategy"]
        match = _probe(row, items, key, arm)
        if phase != "target":
            _check(not row["injected"], "unexpected early, exception or near use")
            continue
        _check(row["prompt"] == family.probe and items == frozen["items"], "target")
        targets[strategy], matches[strategy] = row, match
        actual = transfer.judge(key, row["text"])
        _check(row["actual"] == actual and row["correct"] is (actual == arm), "judge")
        failed = actual != arm
        _check(row["repeat_issued"] is failed, "repeat flag")
        if failed:
            repair = rows[i + 1]
            _followup(row, repair, family.feedback[arm], "repair")
            fixed = transfer.judge(key, repair["text"]) == arm
            _check(row["repair_ok"] is fixed and repair["correct"] is fixed, "repair")
    shadow, auto = targets["shadow"], targets["auto"]
    _check(not shadow["injected"], "hidden control")
    eligible = any("L2b" in i["strategies"] for i in items)
    _check(eligible == any(i["state"] == "active" for i in items), "L2b")
    match = matches["auto"]
    _check(eligible == bool(match), "entry to matcher")
    if match:
        _check(
            match["request_sha256"] == matches["shadow"]["request_sha256"],
            "paired matcher request",
        )
    if not auto["injected"]:
        _check(
            auto["foreground_requests"][0] == shadow["foreground_requests"][0],
            "first foreground request without hint",
        )
    result = json.loads(match["proposal"]) if match else {}
    if len(observations) < len(family.seeds):
        stage = "missing_feedback"
    elif accepted < len(observations):
        stage = "not_recorded"
    elif not eligible:
        stage = "split_support"
    elif result["mode"] == "skip":
        stage = "matcher_skip"
    elif not result["use"]:
        stage = "matcher_empty"
    elif not auto["injected"]:
        stage = "not_injected"
    else:
        stage = "delivered" if auto["correct"] else "answer_failed"
    return {
        "case": key,
        "arm": arm,
        "kind": "choice" if family.choice else "correction",
        "stage": stage,
        "counts": {
            "displays": len(family.seeds),
            "feedback": len(observations),
            "recorded": accepted,
            "missing_field": sum(not o["field_present"] for o in observations),
            "missing_scope": sum(not o["scope_present"] for o in observations),
            "eligible": int(eligible),
            "shadow_l2b": int(bool(shadow["predictions"].get("L2b"))),
            "matched_requests": int(bool(match)),
            "injected": int(auto["injected"]),
            "shadow_first": int(shadow["correct"]),
            "auto_first": int(auto["correct"]),
            "auto_repeats": int(auto["repeat_issued"]),
            "auto_repairs": int(auto["repair_ok"] is True),
        },
        "observations": observations,
        "revision": frozen["revision"],
        "target_run": auto["run_id"],
        "matcher_sha256": match["request_sha256"] if match else None,
        "matcher_result": result,
        "foreground_sha256": {
            k: r["foreground_requests"][0] for k, r in targets.items()
        },
    }


def replay(transfer_root, effect_root):
    """Inspect frozen synthetic logs locally and return a serializable audit."""
    histories, simulation, files = [], {}, {}
    for panel, root in (("transfer", transfer_root), ("effect", effect_root)):
        groups, summary, files[panel] = _read_panel(panel, root)
        rows = [row for group in groups for row in _training(panel, group)]
        simulation[panel] = {
            "counts": dict(Counter(r["status"] for r in rows)),
            "displays": rows,
        }
        if panel == "transfer":
            histories = [_history(group) for group in groups]
            original = summary
    counts = {}
    for kind in ("choice", "correction", "all"):
        subset = [h for h in histories if kind in ("all", h["kind"])]
        totals = Counter()
        for h in subset:
            totals.update(h["counts"])
        counts[kind] = {
            "histories": len(subset),
            "stages": dict(Counter(h["stage"] for h in subset)),
            **totals,
        }
    return {
        "sha256": files,
        "e0": {"counts": counts, "histories": histories, "v3_summary": original},
        "e1": simulation,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("transfer", "effect", "out"):
        parser.add_argument(f"--{arg}", type=Path, required=True)
    args = parser.parse_args()
    report = replay(args.transfer, args.effect)
    for raw in (args.transfer, args.effect):
        if args.out.resolve().is_relative_to(raw.resolve()):
            parser.error("Output must be outside the frozen histories")
    args.out.mkdir(parents=True, exist_ok=False)
    for name, data in report.items():
        effect.write(args.out / f"{name}.json", data)
    print(report["e0"]["counts"])
    print({k: v["counts"] for k, v in report["e1"].items()})
