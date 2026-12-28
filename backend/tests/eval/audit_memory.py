"""Aggregate frozen synthetic evaluation receipts without any outbound calls."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from tests.eval import memory_acceptance, memory_cases, memory_handover
from tests.eval.memory_live import ALIAS, FP, check, content_check, hashed


def total(rows):
    return {
        "count": len(rows),
        **{k: sum(r[k] for r in rows) for k in ("input", "output", "hit", "miss")},
    }


def compile_audit(root: Path):
    ids = set()
    receipts = []
    stages = {}
    groups = {}
    audit = []
    for n in range(1, 6):
        folder = root / f"final{n}"
        manifest = json.loads((folder / "plan.json").read_bytes())
        data = memory_cases.cases(n)
        if n == 5:
            data.extend(memory_acceptance.cases())
            data.extend(memory_handover.cases())
            if manifest["task_sha256"] != hashed(data):
                from tests.eval.memory_holdout import cases as holdout

                data.extend(holdout())
        assert manifest["task_sha256"] == hashed(data)
        rows = []
        for task in data:
            name = task["id"]
            buf = (folder / (name + ".calls.json")).read_bytes()
            calls = json.loads(buf)
            for r in calls:
                assert r["fingerprint"] == FP and r["model"] == ALIAS
                assert r["id"] not in ids
                assert r["input"] == r["hit"] + r["miss"]
                ids.add(r["id"])
            receipts.extend(calls)
            rows.extend(calls)
            b = json.loads((folder / (name + ".json")).read_bytes())
            assert b["case"] == task
            case = {
                "id": name,
                "calls_sha256": hashlib.sha256(buf).hexdigest(),
                "arms": {},
            }
            group = groups.setdefault(name.split("-")[0], {})
            for arm, score in b["arms"].items():
                ans = score["answers"]
                passed = (
                    memory_acceptance.verify(task, ans)
                    if name.startswith("accept-")
                    else content_check(task, ans)
                )
                strict = check(task, ans)
                assert passed == score["passed"] and strict == score["strict"]
                src = score.get("shared_with", arm)
                assert b["arms"][src]["context"] == score["context"]
                (call,) = [c for c in calls if c["role"] == "answer:" + src]
                if ans:
                    assert json.loads(call["content"])["answers"] == ans
                count = group.setdefault(arm, Counter())
                count.update(
                    n=1,
                    correct=int(passed),
                    strict=int(strict),
                    chars=score["chars"],
                    answer_input=call["input"],
                )
                case["arms"][arm] = dict(
                    answers=ans,
                    correct=passed,
                    strict=strict,
                    chars=score["chars"],
                    input=call["input"],
                    source=src,
                )
            if n == 2:
                workers = [c for c in calls if c["role"] == "extract"]
                case["peak_concurrent"] = max(
                    sum(w["start"] <= s["start"] < w["end"] for w in workers)
                    for s in workers
                )
                case["conflicts"] = b["conflicts"]
                case["parent_conflicts"] = b["runtime"]["conflicts"]
                case["parent_count"] = len(b["runtime"]["run_ids"])
                case["merged_count"] = len(b["stored"])
            if n == 5:
                case["rejected_batches"] = len(b["skipped"])
                case["live_facts"] = len(b["stored"])
                case["conflicts"] = b["conflicts"]
            audit.append(case)
        stages[n] = dict(
            task_hash=manifest["task_sha256"],
            usage=total(rows),
            by_role={
                k: total([r for r in rows if r["role"] == k])
                for k in sorted({r["role"] for r in rows})
            },
        )
    return dict(
        model=ALIAS,
        fingerprint=FP,
        usage=total(receipts),
        stages=stages,
        groups=groups,
        cases=audit,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    result = compile_audit(args.root)
    args.out.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf8"
    )
    print(result["usage"])
