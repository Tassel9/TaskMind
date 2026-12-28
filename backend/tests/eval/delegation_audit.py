"""Recheck frozen cases, scores and API ledgers offline; export no provider IDs."""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from tests.eval.delegation_cases import cases
from tests.eval.delegation_contracts import cases as contracts
from tests.eval.delegation_contracts import matches
from tests.eval.memory_live import ALIAS, FP, hashed

KINDS = {
    1: "reuse",
    2: "update",
    3: "recover",
    4: "route",
    "parent_cost": "parent_cost",
    "contracts": "contracts",
    "orchestration": "orchestration",
    "prepared": "prepared",
}
COUNTS = {
    "reuse": {"shared": 1, "resend": 1, "reuse": 1},
    "parent_cost": {"shared": 1, "new": 2, "reuse": 2},
    "update": {"queue": 2, "steer": 2},
    "recover": {"volatile": 1, "durable": 1, "replay": 1},
    "route": {"parent": 3, "host": 2, "direct": 2},
}
COUNTS["contracts"] = COUNTS["route"]
ORCHESTRATED = ("orchestration", "prepared")
COUNTS["orchestration"] = {"parent": 5, "direct": 6}
COUNTS["prepared"] = {"parent": 5, "direct": 5}


def read(path):
    return json.loads(path.read_bytes())


def check(ok, *detail):
    if not ok:
        raise ValueError(detail)


def records(path, seen):
    plan = read(path / "plan.json")
    stage = plan["stage"]
    check(plan["fingerprint"] == FP and plan["model"] == ALIAS, path, "model")
    data = (
        contracts()
        if stage in ("contracts", *ORCHESTRATED)
        else cases(1 if stage == "parent_cost" else stage)
    )
    check(hashed(data) == plan["cases"], path, "changed case set")
    check(not list(path.glob("*.partial*")), path, "partial ledger")
    check(len(list(path.glob("*.calls.json"))) == len(data), path, "unmatched ledgers")
    for case in data:
        key = case["id"]
        item = read(path / (key + ".json"))
        check(item["case"] == case, path, key, "case")
        kind = case.get("kind") or KINDS[stage]
        result = item["result"]
        arms = dict(result["arms"])
        if "first" in result:
            arms["shared"] = result["first"]
        calls = read(path / (key + ".calls.json"))
        check(len(calls) == sum(COUNTS[kind].values()), path, key, "call count")
        check(set(arms) == set(COUNTS[kind]), path, key, "arms")
        for call in calls:
            check(
                call["model"] == ALIAS and call["fingerprint"] == FP, path, key, "model"
            )
            check(call["input"] == call["hit"] + call["miss"], path, key, "usage")
            check(call["id"] and call["id"] not in seen, path, key, "duplicate id")
            seen.add(call["id"])
        for mode, arm in sorted(arms.items()):
            roles = (
                [f"parent_{mode}", f"child_{mode}"]
                if kind == "parent_cost" and mode != "shared"
                else [mode]
            )
            active = [r for r in calls if r["role"] in roles]
            check(len(active) == COUNTS[kind][mode], path, key, mode, "calls")
            check(
                arm["status"]
                == ("final_answer" if kind in ORCHESTRATED else "completed")
                and active[-1]["content"].strip() == arm["answer"].strip(),
                path,
                key,
                mode,
                "response",
            )
            exact = (
                matches
                if kind in ("contracts", *ORCHESTRATED)
                else (lambda raw, exp: raw.strip() == exp)
            )
            answer = (
                case["a1"] if mode == "shared" else case.get("a2", case.get("expected"))
            )
            ok = exact(arm["answer"], answer) and not arm.get("parent_error")
            if kind in ORCHESTRATED:
                expected_tools = ["delegate_agent"] * 2
                if kind == "orchestration" and mode == "direct":
                    expected_tools.insert(0, "open_agent_session")
                check(
                    arm["steps"] == len(expected_tools) + 1
                    and arm["tool_names"] == expected_tools,
                    path,
                    key,
                    mode,
                    "tool order",
                )
                check(
                    arm["answer_ok"] == ok
                    and arm["wire_ok"] == matches(active[-4]["content"], case["wire"])
                    and arm["downstream_ok"] == matches(active[-2]["content"], answer),
                    path,
                    key,
                    mode,
                    "end to end",
                )
                ok = ok and arm["wire_ok"] and arm["downstream_ok"] and arm["flow_ok"]
            check(ok == arm["correct"], path, key, mode, "score")
            if kind in ("route", "contracts"):
                check(
                    arm["wire_ok"] == exact(arm["wire"], case["wire"]),
                    path,
                    key,
                    "wire",
                )
                check(arm["call_count"] == len(active), path, key, "route calls")
                check(
                    active[0]["content"].strip() == arm["source"].strip(),
                    path,
                    key,
                    "source",
                )
                check(
                    active[-2]["content"].strip() == arm["wire"].strip(),
                    path,
                    key,
                    "relay",
                )
            if kind == "update":
                check(
                    arm["draft"].strip() == active[0]["content"].strip(),
                    path,
                    key,
                    "draft",
                )
                check(
                    arm["receipts"] == (1 if mode == "steer" else 2)
                    and arm["applied"] == 1
                    and arm["delivery_attempts"] == 3,
                    path,
                    key,
                    "ack",
                )
                visible = active if mode == "queue" else active[-1:]
                check(
                    arm["stale"]
                    == sum(r["content"].strip() == case["a1"] for r in visible),
                    path,
                    key,
                    mode,
                    "stale",
                )
            if kind == "recover" and mode != "replay":
                check(
                    arm["attempts"] == 2
                    and arm["receipts"] == 1
                    and arm["rejected_late"],
                    path,
                    key,
                    "fencing",
                )
            yield dict(
                batch=path.name,
                kind=kind,
                case=key,
                arm=mode,
                correct=int(ok),
                calls=len(active),
                **{
                    k: sum(c[k] for c in active)
                    for k in ("input", "output", "hit", "miss")
                },
                **{
                    k: arm.get(k)
                    for k in (
                        "ms",
                        "chars",
                        "stale",
                        "receipts",
                        "applied",
                        "attempts",
                        "rejected_late",
                        "wire_ok",
                        "parent_error",
                        "steps",
                        "flow_ok",
                        "downstream_ok",
                        "answer_ok",
                    )
                },
                unchanged=(arm["source"] == arm["wire"] if "wire" in arm else None),
                ledger_sha256=hashed(active),
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("folders", type=Path, nargs="+")
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    ids = set()
    rows = [r for folder in args.folders for r in records(folder, ids)]
    check(len(ids) == sum(r["calls"] for r in rows), "ledger total")
    with args.csv.open("w", encoding="utf8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(len(ids), "unique calls", len(rows), "rows")
    print(Counter(r["batch"] for r in rows))


if __name__ == "__main__":
    main()
