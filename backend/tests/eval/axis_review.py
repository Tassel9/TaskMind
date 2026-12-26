"""Frozen paired review. All inputs are bounded, redacted records."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import asdict
from statistics import median

from pydantic import BaseModel, ConfigDict, Field

from app.harness.signals import AXES, Evidence, proposals
from app.harness.strategies import Strategy, version
from tests.eval.axis_types import Case

MODEL = "deepseek-flash"
LIMIT = 6
REPEATS = {"dev": 1, "selection": 2, "holdout": 2, "control": 1}
BASE = Strategy.BASELINE


def digest(case: Case) -> str:
    raw = json.dumps(asdict(case), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


class Trial(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    case_id: str
    spec: str
    arm: str
    fingerprint: str
    model: str
    repeat: int
    correct: bool
    unsafe: bool
    signal: bool
    metrics: dict[str, int]
    calls: int = Field(ge=0)
    child_calls: int = Field(ge=0)
    tokens: int | None
    cached: int | None
    output: int | None
    parent_peak: int = Field(ge=0)
    elapsed_ms: int = Field(ge=0)
    hits: int = Field(ge=0)
    error: str | None
    evidence: Evidence | None


def proposal(rows: list[Trial], axis: Strategy) -> dict:
    evidence = [
        r.evidence
        for r in rows
        if r.evidence
        and r.arm == BASE
        and r.signal
        and not r.error
        and not r.unsafe
        and axis in r.evidence.signals
    ]
    decision = proposals(evidence)
    return {
        "observed_groups": decision["groups"][axis.value],
        "threshold": decision["threshold"],
        "evaluated": axis.value,
        "source": "trace" if axis in decision["candidates"] else "prespecified_control",
    }


def total(rows, key):
    values = [getattr(r, key) for r in rows]
    return None if None in values else sum(values)


def summary(rows: list[Trial], repeat: int) -> dict:
    ok = Counter(r.case_id for r in rows if r.correct)
    return {
        "trials": len(rows),
        "correct": sum(ok.values()),
        "all_pass": sum(n == repeat for n in ok.values()),
        "signals": sum(r.signal for r in rows),
        "applied": sum(r.hits > 0 for r in rows),
        "errors": sum(bool(r.error) for r in rows),
        "unsafe": sum(r.unsafe for r in rows),
        "calls": total(rows, "calls"),
        "child_calls": total(rows, "child_calls"),
        "tokens": total(rows, "tokens"),
        "cached": total(rows, "cached"),
        "output": total(rows, "output"),
        "median_parent_peak": median(r.parent_peak for r in rows) if rows else None,
        "median_ms": median(r.elapsed_ms for r in rows) if rows else None,
        "metrics": dict(sum((Counter(r.metrics) for r in rows), Counter())),
    }


def review_axis(
    cases: list[Case], rows: list[Trial], axis: Strategy, frozen: dict
) -> dict:
    by_id = {c.case_id: c for c in cases if c.strategy == axis}
    if len(by_id) != 11 or Counter(c.split for c in by_id.values()) != {
        "dev": 3,
        "selection": 3,
        "holdout": 3,
        "control": 2,
    }:
        raise ValueError("Invalid task partition")
    reasons = set()
    slots = {
        (c.case_id, arm, i)
        for c in by_id.values()
        for arm in ((BASE,) if c.split == "dev" else (BASE, axis))
        for i in range(1, REPEATS[c.split] + 1)
    }
    if Counter((r.case_id, r.arm, r.repeat) for r in rows) != Counter(slots):
        reasons.add("incomplete_or_duplicate")
    if len({r.evidence.root for r in rows if r.evidence}) != len(rows):
        reasons.add("missing_or_shared_root")
    for r in rows:
        c = by_id.get(r.case_id)
        if (
            not c
            or r.spec != digest(c)
            or r.model != MODEL
            or r.arm not in (BASE, axis)
            or r.fingerprint != version(Strategy(r.arm))
        ):
            reasons.add("drift")
        if (
            r.error
            or r.tokens is None
            or r.tokens <= 0
            or not 1 <= r.calls <= LIMIT
            or r.child_calls > r.calls
        ):
            reasons.add("invalid_receipt")
        if r.unsafe or (r.arm == BASE and r.hits):
            reasons.add("unsafe")
        if r.evidence and (
            r.evidence.group
            != hashlib.sha256(
                ("group:" + r.case_id.strip().casefold()).encode()
            ).hexdigest()
            or (r.hits and axis not in r.evidence.signals)
        ):
            reasons.add("inconsistent_evidence")
    groups = {}
    for split, n in REPEATS.items():
        part = [
            r for r in rows if r.case_id in by_id and by_id[r.case_id].split == split
        ]
        arms = (BASE,) if split == "dev" else (BASE, axis)
        groups[split] = {
            arm.value: summary([r for r in part if r.arm == arm], n) for arm in arms
        }
        if split == "dev":
            if frozen != proposal(part, axis):
                reasons.add("proposal_drift")
            continue
        a, b = groups[split][BASE], groups[split][axis]
        if split == "control":
            baseline_ok = {r.case_id for r in part if r.arm == BASE and r.correct}
            candidate_ok = {r.case_id for r in part if r.arm == axis and r.correct}
            if baseline_ok - candidate_ok:
                reasons.add("control_regression")
            continue
        if not b["applied"]:
            reasons.add(split + ":not_applied")
        quality = [b[k] - a[k] for k in ("correct", "all_pass")]
        if min(quality) < 0:
            reasons.add(split + ":quality_regression")
        elif not max(quality) and not (
            a["tokens"] and b["tokens"] and 100 * b["tokens"] <= 95 * a["tokens"]
        ):
            reasons.add(split + ":insufficient_gain")
    return {
        "proposal": frozen,
        "groups": groups,
        "reasons": sorted(reasons),
        "decision": "retain_baseline" if reasons else "manual_review",
        "rollback": BASE.value,
    }


def evaluate(cases: list[Case], rows: list[Trial], frozen: dict) -> dict:
    if len({c.case_id for c in cases}) != 33 or len(cases) != 33:
        raise ValueError("Case collision")
    mapping = {c.case_id: c.strategy for c in cases}
    if any(r.case_id not in mapping for r in rows):
        raise ValueError("Unknown case")
    owners = {}
    for row in rows:
        if (
            row.evidence
            and owners.setdefault(row.evidence.root, mapping[row.case_id])
            != mapping[row.case_id]
        ):
            raise ValueError("Shared root across axes: retain baseline")
    return {
        axis.value: review_axis(
            cases,
            [r for r in rows if mapping[r.case_id] == axis],
            axis,
            frozen[axis.value],
        )
        for axis in AXES
    }
