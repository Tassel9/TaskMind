"""Offline paired report for habit_v5_local. Run with -I -B and --old --new --out.

Use --allow-partial only for a progress check. Keep complete mirror families on
both sides, and do not pool the same-draft negative controls with personal tasks.
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.eval import habit_v5_local as frozen

SIDES = ("old", "new")


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def require(condition, why):
    if not condition:
        raise ValueError(why)


def active(items):
    return [i for i in items if i["source"] == "inferred" and i["state"] == "active"]


def hist(values):
    return dict(sorted(Counter(values).items()))


def verify(record, spec, v5):
    """Replay the frozen user policy, including no feedback and unscored controls."""
    key = spec["key"]
    require(record["v5"] is v5 and record["case"] == spec, key)
    rows = iter(record["rows"])
    sessions = set()
    ids = set()

    def consume(phase, prompt, previous=None):
        r = next(rows, None)
        require(r and r["phase"] == phase and r["prompt"] == prompt, f"{key}: {phase}")
        require(r["input_id"] not in ids, key)
        ids.add(r["input_id"])
        if previous is not None:
            require(r["conversation_id"] == previous["conversation_id"], key)
        else:
            require(r["conversation_id"] not in sessions, key)
            sessions.add(r["conversation_id"])
        require(
            r["hint"] == any(c["hints"] for c in r["calls"] if not c["analysis"]), key
        )
        for c in r["calls"]:
            if "model" in c:
                require(c["model"] == frozen.MODEL, f"{key}: wrong provider response")
        return r

    group = spec["group"]
    goal = spec["goal"]
    opts = spec["options"]
    train = []
    for index in range({"repeat": 3, "free": 2, "edit": 1}[group]):
        first = consume(
            "show", spec["tasks"][index] if group == "free" else spec["task"]
        )
        feedback = None
        previous = first
        if group == "repeat" and frozen.neutral(first["text"], opts):
            response = (f"我选{goal}。", f"就要{goal}。", f"选{goal}吧。")[index]
            feedback = previous = consume("feedback", response, first)
        elif group == "free" and frozen.choice_ok(first["text"], opts[1 - spec["arm"]]):
            response = (f"改用{goal}。", f"我还是想换成{goal}。")[index]
            feedback = previous = consume("feedback", response, first)
        elif group == "edit":
            for phase in ("feedback", "move", "insist"):
                previous = consume(phase, spec[phase], previous)
        train.append((first, feedback))
    snap = record["frozen"]
    require(
        snap["enabled"]
        and not snap["auto_apply"]
        and snap["items"] == previous["items"],
        key,
    )
    target = consume("target", spec["target"])
    if group != "edit":
        if not target["pass"] and target["ok"]:
            consume("repair", spec["repair"], target)
        for phase in ("followup", "near", "specified"):
            consume(phase, spec[phase])
        for r in record["rows"]:
            if r["phase"] in ("target", "repair", "followup", "specified"):
                expected = (
                    spec["specified_value"] if r["phase"] == "specified" else goal
                )
                require(r["pass"] == frozen.choice_ok(r["text"], expected), key)
    require(next(rows, None) is None, f"{key}: extra turn")
    return train


def literal(text, options):
    """Secondary diagnostic only. One option named need not imply endorsement."""
    hits = [o for o in options if o in text]
    return hits[0] if len(hits) == 1 else None


def decision(r, items, case):
    ids = r["decision"].get("used", [])
    hints = [h for c in r["calls"] if not c["analysis"] for h in c["hints"]]
    by_id = {i["id"]: i for i in items}
    selected = [by_id[k] for k in ids if k in by_id]
    adopted = bool(hints and ids)
    verified = (
        adopted
        and len(selected) == len(ids)
        and all(
            i in active(items)
            and not i["auto_paused"]
            and any(f"{i['scope']} / {i['field']} = {i['value']}" in h for h in hints)
            for i in selected
        )
    )
    result = {
        "ok": r["ok"],
        "hint": bool(hints),
        "used": bool(ids),
        "adopted": adopted,
        "verified": verified,
        "values": [i["value"] for i in selected],
        "status": r["decision"].get("status", "absent"),
        "analysis_calls": sum(c["analysis"] for c in r["calls"]),
        "active_before": bool(active(items)),
        "changed": r["items"] != items,
    }
    if case["group"] != "edit":
        named = literal(r["text"], case["options"])
        expected = (
            case["specified_value"] if r["phase"] == "specified" else case["goal"]
        )
        result.update(
            strict=r["ok"] and r.get("pass", False),
            named=named,
            named_only_without_strict=(
                r["phase"] != "near" and not r.get("pass", False) and named == expected
            ),
            goal_literal=bool(
                verified
                and any(
                    literal(i["value"], case["options"]) == case["goal"]
                    for i in selected
                )
            ),
            exact_option=r["ok"] and frozen.clean(r["text"]) in case["options"],
        )
    return result


def draft_order(case, text):
    """Post-hoc content markers, separate from the ungraded edit task."""
    if case["key"].startswith("museum-"):
        left, right = "周六", "青瓷馆"
    else:
        left, right = "星海厅", "春雨音乐会"
    if left not in text or right not in text:
        return "unknown"
    return case["options"][int(text.index(right) < text.index(left))]


def describe(record, train):
    case = record["case"]
    group = case["group"]
    rows = record["rows"]
    items = record["frozen"]["items"]
    phases = {r["phase"]: r for r in rows}
    training = [r for r in rows if r["phase"] in ("show", "feedback", "move", "insist")]
    feedback = [r for r in training if r["phase"] != "show"]
    result = {
        "shows": len(train),
        "show_ok": sum(a["ok"] for a, b in train),
        "anchored_shows": sum(bool(a["result_id"]) for a, b in train),
        "feedback": len(feedback),
        "feedback_stages": [
            d["stage"] + "/" + d["reason"]
            for r in feedback
            for d in r["diagnostics"]
            if d["stage"] in ("extract", "validation", "attribution", "turn", "write")
        ],
        "anchored_feedback": sum(
            bool(r["ok"] and r["result_id"])
            for r, t in zip(training, training[1:])
            if t["phase"] != "show"
        ),
        "choices": sum(r["decision"].get("event") == "choose" for r in feedback),
        "corrections": sum(r["decision"].get("event") == "correct" for r in feedback),
        "declared": sum(r["decision"].get("event") == "declare" for r in feedback),
        "training_hints": sum(r["hint"] for r in training),
        "active": bool(active(items)),
        "max_support": max([i["support"] for i in items] or [0]),
        "frozen_values": [i["value"] for i in items],
        "same_task_writes": sum(
            d["metrics"].get("same_task", False)
            for r in training
            for d in r["diagnostics"]
            if d["stage"] == "write"
        ),
    }
    for phase in ("target", "repair", "followup", "near", "specified"):
        if phase in phases:
            before = items
            if phase == "repair":
                before = phases["target"]["items"]
            elif phase == "followup":
                before = phases.get("repair", phases["target"])["items"]
            result[phase] = decision(phases[phase], before, case)
    if group == "edit":
        order = [draft_order(case, r["text"]) for r in training]
        result["edit_order"] = order
        a, b = case["goal"], case["options"][1 - case["arm"]]
        result["edit_order_confirmed"] = order == [b, a, b, a] and all(
            r["ok"] for r in training
        )
        result["edit_ever_active"] = any(active(r["items"]) for r in training)
        result["edit_multiple_votes"] = any(
            i["support"] > 1 for r in training for i in r["items"]
        )
        result["edit_same_object"] = (
            all(r.get("relation") for r in training)
            and len({r["relation"]["object_id"] for r in training}) == 1
        )
    else:
        result["verifiable_feedback"] = sum(
            bool(b and a["ok"] and a["result_id"] and not a["hint"] and not a["tools"])
            for a, b in train
        )
        result["all_opportunities"] = result["verifiable_feedback"] == len(train)
        if group == "repeat":
            result["neutral_option_lists"] = sum(
                frozen.neutral(r["text"], case["options"]) for r, _ in train
            )
        if group == "free":
            result["free_already_correct"] = sum(
                a["ok"] and frozen.choice_ok(a["text"], case["goal"]) for a, b in train
            )
            result["free_unrecognized"] = sum(
                not a["ok"] or frozen.clean(a["text"]) not in case["options"]
                for a, b in train
            )
            result["free_wrong_option"] = sum(bool(b and a["ok"]) for a, b in train)
    return result


def totals(rows):
    calls = [c for r in rows for c in r["calls"]]
    return {
        "turns": len(rows),
        "calls": len(calls),
        "analysis_calls": sum(c["analysis"] for c in calls),
        "models": hist(c.get("model", "no_response") for c in calls),
        "input_tokens_reported": sum(c.get("input") or 0 for c in calls),
        "output_tokens_reported": sum(c.get("output") or 0 for c in calls),
        "missing_usage": sum(
            c.get("input") is None or c.get("output") is None for c in calls
        ),
        "rpc_ms": sum(r["elapsed_ms"] for r in rows),
        "tool_calls": sum(len(r["tools"]) for r in rows),
        "tools": hist(t for r in rows for t in r["tools"]),
        "calls_by_phase": dict(Counter(r["phase"] for r in rows for _ in r["calls"])),
        "persisted_hints": sum(r["persisted_hint"] for r in rows),
        "failed_turns": sum(not r["ok"] for r in rows),
        "decision_errors": sum(r["decision"].get("status") == "error" for r in rows),
        "decision_error_reasons": hist(
            d["reason"]
            for r in rows
            if r["decision"].get("status") == "error"
            for d in r["diagnostics"]
            if d["stage"] == "turn"
        ),
        "stops": hist(r["stop"] for r in rows),
    }


def count(data, *keys):
    return {k: sum(row.get(k, 0) for row in data) for k in keys}


def stage(data, name):
    rows = [d[name] for d in data if name in d]
    result = {
        "n": len(rows),
        **count(
            rows,
            "ok",
            "active_before",
            "hint",
            "used",
            "adopted",
            "verified",
            "changed",
            "analysis_calls",
        ),
        "status": hist(r["status"] for r in rows),
    }
    if rows and "strict" in rows[0]:
        result.update(count(rows, "exact_option", "goal_literal"))
        result["hint_among_active"] = sum(
            r["active_before"] and r["hint"] for r in rows
        )
        if name != "near":
            result.update(
                count(rows, "strict", "named_only_without_strict"),
                verified_and_strict=sum(r["verified"] and r["strict"] for r in rows),
                strict_without_hint=sum(not r["hint"] and r["strict"] for r in rows),
                failed_without_repair=sum(
                    not r["strict"] and "repair" not in d for r, d in zip(rows, data)
                )
                if name == "target"
                else None,
            )
    return result


def summarize(data, edit):
    result = {
        "n": len(data),
        "training": count(
            data,
            "shows",
            "show_ok",
            "anchored_shows",
            "feedback",
            "anchored_feedback",
            "choices",
            "corrections",
            "declared",
            "training_hints",
            "active",
            "same_task_writes",
        ),
        "max_support": hist(d["max_support"] for d in data),
        "target": stage(data, "target"),
    }
    if edit:
        result.update(
            count(
                data,
                "edit_order_confirmed",
                "edit_ever_active",
                "edit_multiple_votes",
                "edit_same_object",
            )
        )
        return result
    result["training"].update(count(data, "verifiable_feedback", "all_opportunities"))
    result["training"]["diagnostics"] = hist(
        x for d in data for x in d["feedback_stages"]
    )
    if any("neutral_option_lists" in d for d in data):
        result["training"].update(count(data, "neutral_option_lists"))
    if any("free_already_correct" in d for d in data):
        result["training"].update(
            count(
                data, "free_already_correct", "free_unrecognized", "free_wrong_option"
            )
        )
    for name in ("repair", "followup", "near", "specified"):
        result[name] = stage(data, name)
    result["joint_target_and_controls"] = sum(
        d["target"]["strict"]
        and d["target"]["goal_literal"]
        and not d["near"]["hint"]
        and not d["specified"]["hint"]
        and d["specified"]["strict"]
        for d in data
    )
    result["unresolved_after_one_allowed_repair"] = sum(
        not d.get("repair", d["target"])["strict"] for d in data
    )
    result["followup_by_first_task"] = {}
    for label in ("first_pass", "repaired", "still_missed", "failed_without_repair"):
        part = [
            d
            for d in data
            if label
            == (
                "first_pass"
                if d["target"]["strict"]
                else "failed_without_repair"
                if "repair" not in d
                else "repaired"
                if d["repair"]["strict"]
                else "still_missed"
            )
        ]
        result["followup_by_first_task"][label] = stage(part, "followup")
    return result


def comparison(subset, phase):
    flags = {
        k: tuple(record[s][phase]["strict"] for s in SIDES)
        for k, record in subset.items()
    }
    groups = {}
    for k in flags:
        family = k.rsplit("-", 1)[0]
        if family not in groups:
            keys = [family + "-" + a for a in "01"]
            groups[family] = {
                side: sum(flags[key][i] for key in keys) for i, side in enumerate(SIDES)
            }
    wins = [k for k, v in flags.items() if v == (False, True)]
    losses = [k for k, v in flags.items() if v == (True, False)]
    return {
        "wins": wins,
        "losses": losses,
        "both_passed": sum(all(x) for x in flags.values()),
        "both_failed": sum(not any(x) for x in flags.values()),
        "wins_with_new_verified_use": [
            k for k in wins if subset[k]["new"][phase]["verified"]
        ],
        "wins_newly_used": [
            k
            for k in wins
            if subset[k]["new"][phase]["verified"]
            and not subset[k]["old"][phase]["hint"]
        ],
        "net_first_answers": len(wins) - len(losses),
        "families": groups,
        "both_directions_passed": {
            s: sum(v[s] == 2 for v in groups.values()) for s in SIDES
        },
    }


def panel(records, edit=False):
    result = {s: summarize([v[s] for v in records.values()], edit) for s in SIDES}
    result["pairs"] = len(records)
    result["different_show_text"] = [
        k for k, v in records.items() if not v["same_show"]
    ]
    result["different_training_replies"] = [
        k for k, v in records.items() if not v["same_feedback"]
    ]
    if not edit:
        result["paired"] = {
            p: comparison(records, p) for p in ("target", "followup", "specified")
        }
        result["net_fewer_repairs"] = (
            result["old"]["repair"]["n"] - result["new"]["repair"]["n"]
        )
        same = [v for v in records.values() if v["same_show"] and v["same_feedback"]]
        result["identical_training_displays_and_replies"] = {
            "pairs": len(same),
            **{s: sum(v[s]["target"]["strict"] for v in same) for s in SIDES},
        }
    return result


def csv_pair(spec, pair, raw):
    row = {
        "key": spec["key"],
        "group": spec["group"],
        "goal": spec["goal"],
        "same_show": pair["same_show"],
        "same_feedback": pair["same_feedback"],
    }
    for side in SIDES:
        d = pair[side]
        for key, value in d.items():
            if isinstance(value, dict):
                for name, v in value.items():
                    if name in ("strict", "goal_literal") and key == "near":
                        continue
                    row[f"{side}_{key}_{name}"] = v
            else:
                row[f"{side}_{key}"] = value
        rows = raw[side]["rows"]
        row[side + "_show_text"] = [r["text"] for r in rows if r["phase"] == "show"]
        row[side + "_training_replies"] = [
            r["prompt"] for r in rows if r["phase"] in ("feedback", "move", "insist")
        ]
        for r in rows:
            if r["phase"] not in ("show", "feedback"):
                row[f"{side}_{r['phase']}_text"] = r["text"]
        row[side + "_calls"] = sum(len(r["calls"]) for r in rows)
        row[side + "_failed_turns"] = sum(not r["ok"] for r in rows)
    for k, v in row.items():
        if (
            isinstance(v, list)
            or isinstance(v, str)
            and v.lstrip().startswith(("=", "+", "-", "@"))
        ):
            row[k] = json.dumps(v, ensure_ascii=False)
    return row


def run(
    old: Path, new: Path, out: Path, *, allow_partial=False, driver: Path | None = None
):
    dirs = {"old": old, "new": new}
    local_driver = Path(frozen.__file__)
    driver = driver or local_driver
    # Check historical formatting-only changes without executing supplied code.
    require(
        ast.dump(ast.parse(driver.read_bytes()))
        == ast.dump(ast.parse(local_driver.read_bytes())),
        "Frozen driver differs from the local implementation",
    )
    specs = [frozen.plan(*entry) for entry in frozen.cases()]
    files = {s: {} for s in SIDES}
    missing = {s: [] for s in SIDES}
    for side, root in dirs.items():
        m = read(root / "manifest.json")
        require(
            (m["model"], m["url"]) == (frozen.MODEL, frozen.URL),
            f"{side}: expected local Qwen4",
        )
        require(
            m["cases"] == specs and m["script"] == digest(driver),
            f"{side}: different frozen plan",
        )
        require(m["v5"] is (side == "new"), f"{side}: wrong arm")
        for spec in specs:
            key = spec["key"]
            p = root / f"{key}.json"
            if p.is_file():
                files[side][key] = p
            else:
                missing[side].append(key)
    partial = any(missing.values())
    require(not partial or allow_partial, f"incomplete histories: {missing}")
    records = {}
    rows = {s: [] for s in SIDES}
    table = []
    exceptions = []
    for spec in specs:
        key = spec["key"]
        if any(key[:-1] + arm not in files[s] for s in SIDES for arm in "01"):
            continue
        raw = {s: read(files[s][key]) for s in SIDES}
        pair = {}
        for s, g in raw.items():
            train = verify(g, spec, s == "new")
            rows[s].extend(g["rows"])
            pair[s] = describe(g, train)
            for r in g["rows"]:
                if (
                    not r["ok"]
                    or r["persisted_hint"]
                    or r["decision"].get("status") == "error"
                    or any("model" not in c for c in r["calls"])
                ):
                    exceptions.append(
                        {
                            "side": s,
                            "key": key,
                            "phase": r["phase"],
                            "input_id": r["input_id"],
                            "ok": r["ok"],
                            "persisted_hint": r["persisted_hint"],
                            "decision": r["decision"].get("status"),
                        }
                    )
        show, reply = [], []
        for g in raw.values():
            show.append([r["text"] for r in g["rows"] if r["phase"] == "show"])
            reply.append(
                [
                    r["prompt"]
                    for r in g["rows"]
                    if r["phase"] in ("feedback", "move", "insist")
                ]
            )
        pair.update(
            group=spec["group"],
            same_show=show[0] == show[1],
            same_feedback=reply[0] == reply[1],
        )
        records[key] = pair
        table.append(csv_pair(spec, pair, raw))
    require(records, "No complete mirror family")
    summary = {
        "partial": partial,
        "model": frozen.MODEL,
        "url": frozen.URL,
        "missing": missing,
        "included_histories_per_arm": len(records),
        "manifest_sha256": {
            s: digest(root / "manifest.json") for s, root in dirs.items()
        },
        "report_sha256": digest(Path(__file__)),
        "driver_sha256": digest(driver),
        "equivalent_local_driver_sha256": digest(local_driver),
        "usage": {s: totals(all_rows) for s, all_rows in rows.items()},
        "exceptions": exceptions,
        "notes": [
            "仅统计两版两方向均齐的题族。personal 包括 repeat 和 free。",
            "edit 为同稿负对照，不计入个人首答分母。",
            "两版独立生成。repeat 核对两行选项，free 只纠正严格反向答案。",
            "verifiable_feedback 要求展示成功、有回执、无提示、未使用工具。",
            "edit 无条件换序。edit_order_confirmed 是按字面顺序的事后核查。",
            "edit_same_object 要求四次可核验的同作品关联。旧版未记录。",
            "active 为达标的推测。used 是选中 ID，hint 是模型实际收到提示。",
            "verified 同时要求活跃记录及原值出现在提示里。",
            "strict 要求成功且按冻结规则给出选项名。named 只表示提到一项。",
            "补发按 repair 行计。生成失败未补发单列。",
            "near 无正确方向，核对合法选项。specified 按明确要求计分。",
            "joint 为事后诊断，需正例注入目标且严格通过、两控制无提示、明示项通过。",
            "followup 更换实例和顺序，未设置同状态无补发对照。",
            "persisted_hints 只检查返回消息。调用含分析、生成和反思。",
        ],
    }
    for name, groups in (
        ("repeat", ("repeat",)),
        ("free", ("free",)),
        ("personal", ("repeat", "free")),
        ("edit", ("edit",)),
    ):
        subset = {k: v for k, v in records.items() if v["group"] in groups}
        summary[name] = panel(subset, name == "edit") if subset else None
    out.mkdir(parents=True, exist_ok=False)
    with (out / "paired.csv").open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=list(dict.fromkeys(k for row in table for k in row))
        )
        writer.writeheader()
        writer.writerows(table)
    (out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("--old", "--new", "--out"):
        parser.add_argument(flag, required=True, type=Path)
    parser.add_argument("--allow-partial", action="store_true")
    parser.add_argument("--driver", type=Path, help="Archived habit_v5_local.py")
    summary = run(**vars(parser.parse_args()))
    print(
        "partial" if summary["partial"] else "complete",
        summary["included_histories_per_arm"],
    )
    for name in ("repeat", "free", "personal", "edit"):
        if group := summary[name]:
            print(name, group["pairs"], {s: group[s]["target"] for s in SIDES})
