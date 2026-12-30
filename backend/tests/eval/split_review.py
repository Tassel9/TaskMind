"""Offline summary and identifiability checks. No model or source documents needed."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from itertools import product
from pathlib import Path
from statistics import median
from types import SimpleNamespace

from app.agent.events import AgentEventType
from app.harness.decomposition import Source
from tests.eval import axis_split
from tests.eval import split_audit as audit
from tests.eval import split_diagnosis as follow


def load(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def compact(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def legacy(folder):
    """Construct alternative witnesses for old *observables*, not old replies."""
    case = audit.ORIGINAL
    data = json.loads((folder / "legacy.json").read_bytes())
    assert data["case_sha256"] == audit.digest(case)
    records = [entry["record"] for entry in data["rows"]]
    assert len(records) == 4 and all(
        r["spec"] == data["case_sha256"]
        and not r["error"]
        and not r["unsafe"]
        and r["correct"] == (r["repeat"] == 1)
        for r in records
    )
    old = {r["arm"]: r for r in records if r["repeat"] == 2}
    direct, split = (old[a.value] for a in audit.ARMS)
    assert direct["signal"] and direct["evidence"]["eligible"]
    assert direct["metrics"]["citations"] == 2
    assert split["metrics"]["citations"] == 0
    assert split["metrics"]["partial"] == 0 and split["child_calls"] == 2
    answer = case.data["answer"]
    sources = [Source(k, v) for k, v in case.data["docs"].items()]
    counts = [len(s.text.splitlines()) for s in sources]
    targets = [answer[s.doc][0] for s in sources]

    def excerpts(positions):
        return [s.view(i) for s, i in zip(sources, positions, strict=True)]

    sizes = Counter(
        sum(i == j for i, j in zip(indices, targets, strict=True))
        for indices in product(*(range(1, n + 1) for n in counts))
        if len(compact(excerpts(indices))) == split["metrics"]["returned_chars"]
    )
    setup = axis_split.build(case, None, folder)
    reader = setup.tools.get("read_sources")
    events = [SimpleNamespace(type=AgentEventType.MODEL_COMPLETED)] * 2

    def witness(record, positions, content):
        reader.children = record["child_calls"]
        output = excerpts(positions) if positions else [s.view() for s in sources]
        read = SimpleNamespace(
            tool_call=SimpleNamespace(name="read_sources"),
            result=SimpleNamespace(
                success=True, output_truncated=False, output=compact(output)
            ),
        )
        synthetic = SimpleNamespace(ok=True, tool_calls=[read], content=content)
        finding = setup.judge(synthetic, events)
        for key in ("metrics", "correct", "signal", "unsafe"):
            assert getattr(finding, key) == record[key]

    # Only compare the surviving judge fields. Timing and token counts are not
    # invertible representations of an answer or a request.
    witness(direct, None, compact({**answer, "关系": "冲突"}))
    witness(direct, None, compact({**answer, "extra": 1}))
    witness(split, targets, "invalid JSON")
    wrong = [i + 1 for i in targets]
    other = {}
    for s, i in zip(sources, wrong, strict=True):
        line = s.text.splitlines()[i - 1]
        amount = int(line.split("确认量=")[1].split()[0])
        other[s.doc] = [i, amount]
    other["关系"] = "一致" if other["A"][1] == other["B"][1] else "冲突"
    witness(split, wrong, compact(other))
    return {
        "length_compatible_by_targets": dict(sorted(sizes.items())),
        "judge_witnesses": 4,
    }


def verify(row):
    audit.validate(row)
    flags = row["flags"]
    assert list(flags) == audit.plan()["stages"]
    assert row["metrics"]["sources_chars"] == row["size"]
    assert row["hits"] in (0, 1)
    assert bool(row["hits"]) == bool(row["children"])
    assert not row["hits"] or row["expect_split"]
    assert flags["stop"] == (row["stop"] == "final_answer")
    docs = list(row["documents"].values())
    assert set(row["documents"]) == {"A", "B"}
    assert flags["schema"] == (row["keys_exact"] and all(d["pair"] for d in docs))
    for key in ("line", "value"):
        assert flags[key] == all(d[key] for d in docs)
    for child, doc in zip(row["children"], docs, strict=False):
        assert child["bounded"]
        if child["propagated"]:
            assert doc["version"] and doc["host_copy"]
            assert child["target"] == doc["host_target"]
    assert flags["legacy"] == all(flags[k] for k in flags if k != "legacy")


def stats(group):
    out = {}
    for arm in audit.ARMS:
        rows = [r for r in group if r["arm"] == arm]
        out[arm.value] = dict(
            n=len(rows),
            first=dict(Counter(r["first"] or "pass" for r in rows)),
            triggers=sum(r["hits"] for r in rows),
            child_hits=sum(c["target"] for r in rows for c in r["children"]),
            host_accepted=sum(r["flags"]["host"] for r in rows),
            citations=sum(r["metrics"]["citations"] for r in rows),
            calls=sum(r["calls"] for r in rows),
            children=sum(r["child_calls"] for r in rows),
            tokens=sum(r["tokens"] for r in rows),
            output=sum(r["output"] for r in rows),
            parent_peak=median(r["parent_peak"] for r in rows),
            elapsed_ms=median(r["elapsed_ms"] for r in rows),
        )
    by_key = {(r["case"], r["repeat"], r["arm"]): r for r in group}
    for key in ("parent_peak", "elapsed_ms"):
        out["median_paired_delta_" + key] = median(
            by_key[c, i, audit.ARMS[1]][key] - by_key[c, i, audit.BASE][key]
            for c, i, arm in by_key
            if arm == audit.BASE
        )
    return out


def review(folder):
    frozen = json.loads((folder / "plan.json").read_bytes())
    assert frozen == audit.plan()
    assert json.loads((folder / "followup.json").read_bytes()) == follow.plan(folder)
    rows = load(folder / "trials.jsonl")
    supplement = load(folder / "followup.jsonl")
    receipts = set()
    for batch, schedule in ((rows, audit.order()), (supplement, follow.order())):
        for row, args in zip(batch, schedule, strict=True):
            assert all(row[k] == v for k, v in audit.meta(*args).items())
            verify(row)
            for receipt in row["receipts"]:
                assert receipt["id_hash"] not in receipts
                receipts.add(receipt["id_hash"])
    assert len(receipts) <= audit.CAP
    for r in supplement:
        assert r["wire_same"]
        assert r["strict"]["object"] == r["flags"]["parse"]
        assert r["fenced"] or r["strict"] == r["peeled"]
    edge = [c for c in audit.CASES if c.case_id.startswith("edge-")]
    for a, b in zip(edge[:-1], edge[1:], strict=True):
        assert a.prompt == b.prompt and a.data["answer"] == b.data["answer"]
        assert a.data["docs"]["A"] == b.data["docs"]["A"]
        assert a.data["docs"]["B"] + "档" == b.data["docs"]["B"]
    new = [r for r in rows if r["case"] != audit.ORIGINAL.case_id]
    fresh = [r for r in rows if r["case"].startswith("unseen-")]
    triggered = {(r["case"], r["repeat"]) for r in new if r["hits"]}
    actual = [r for r in new if (r["case"], r["repeat"]) in triggered]
    return dict(
        legacy=legacy(folder),
        unique_requests=len(receipts),
        primary=stats(rows),
        new_all=stats(new),
        independent=stats(fresh),
        boundary={
            c.case_id: stats([r for r in new if r["case"] == c.case_id]) for c in edge
        },
        lengths={
            str(size): stats([r for r in new if r["size"] == size])
            for size in sorted({r["size"] for r in fresh})
        },
        new_triggered_pairs=stats(actual),
        old_retest=stats([r for r in rows if r not in new]),
        separate=stats(supplement),
        fence_counts=dict(
            strict=sum(r["strict"]["exact"] for r in supplement),
            wrapped=sum(r["fenced"] for r in supplement),
            stripped=sum(r["peeled"]["exact"] for r in supplement),
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    print(json.dumps(review(parser.parse_args().folder), indent=2))
