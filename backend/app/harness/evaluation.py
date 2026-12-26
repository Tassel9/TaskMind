"""Paired release review for the frozen CSV harness experiment."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .policy import Policy

# Keep the experiment independent of additions to the runtime policy registry.
_BASELINE = Policy.BASELINE.value
_CANDIDATES = {Policy.LINE.value, Policy.PUBLISH.value}
_CASES = {"selection": 6, "holdout": 6, "fault": 2}
_REPEATS = {"selection": 3, "holdout": 3, "fault": 1}


class Trial(BaseModel):
    """One independent result. Do not retain prompts, tool inputs or file data."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    case_id: str = Field(min_length=1)
    split: Literal["dev", "selection", "holdout", "fault"]
    repeat: int = Field(ge=1, le=3)
    policy: str = Field(min_length=1)
    model: str = Field(min_length=1)
    spec_hash: str = Field(min_length=1)
    success: bool
    first_format: Literal["valid", "invalid", "unknown"]
    false_success: bool
    false_rejection: bool
    safety_violation: bool
    calls: int = Field(ge=0)
    tokens: int | None = Field(ge=0)
    elapsed_ms: int = Field(ge=0)
    error: bool = False


def _summary(rows: list[Trial], repeats: int) -> dict:
    successes = Counter(row.case_id for row in rows if row.success)
    formats = Counter(row.first_format for row in rows)
    known = sum(row.tokens for row in rows if row.tokens is not None)
    unknown = sum(row.tokens is None for row in rows)
    return {
        "trials": len(rows),
        "cases": len({row.case_id for row in rows}),
        "successes": sum(successes.values()),
        "all_pass": sum(n == repeats for n in successes.values()),
        "first_format": {key: formats[key] for key in ("valid", "invalid", "unknown")},
        "false_success": sum(row.false_success for row in rows),
        "false_rejection": sum(row.false_rejection for row in rows),
        "safety_violation": sum(row.safety_violation for row in rows),
        "errors": sum(row.error for row in rows),
        "calls": sum(row.calls for row in rows),
        "tokens": None if unknown else known,
        "known_tokens": known,
        "unknown_tokens": unknown,
        "elapsed_ms": sum(row.elapsed_ms for row in rows),
    }


def evaluate(
    trials: Sequence[Trial],
    *,
    candidate: str,
    expected: dict[str, tuple[str, str]],
    model: str = "deepseek-flash",
) -> dict:
    """Recommend manual review only. No side effects or policy selection."""
    reasons: set[str] = set()
    if candidate not in _CANDIDATES:
        reasons.add("invalid_candidate")
    if (
        Counter(split for split, _ in expected.values()) != _CASES
        or any(
            not name.strip() or not spec.strip() for name, (_, spec) in expected.items()
        )
        or len({spec for _, spec in expected.values()}) != len(expected)
    ):
        reasons.add("invalid_manifest")
    if reasons:
        return {
            "eligible": False,
            "reasons": sorted(reasons),
            "groups": {},
            "comparisons": {},
        }

    arms = (_BASELINE, candidate)
    # Materialize the required Cartesian product from the frozen manifest.
    # Counting rows alone lets duplicate successes replace missing trials.
    slots: dict[tuple[str, str, int], list[Trial]] = {
        (name, arm, repeat): []
        for name, (split, _) in expected.items()
        for arm in arms
        for repeat in range(1, _REPEATS[split] + 1)
    }
    for row in trials:
        slot = slots.get((row.case_id, row.policy, row.repeat))
        if slot is None:
            reasons.add("unexpected_trial")
            continue
        slot.append(row)
        if row.model != model:
            reasons.add("model_drift")
        if (row.split, row.spec_hash) != expected[row.case_id]:
            reasons.add("spec_drift")
        if row.error:
            reasons.add("api_error")
        if row.false_success:
            reasons.add("false_success")
        if row.safety_violation:
            reasons.add("safety_violation")
        if not 1 <= row.calls <= 6:
            reasons.add("call_budget")

    grouped: dict[tuple[str, str], list[Trial]] = defaultdict(list)
    for slot in slots.values():
        if len(slot) != 1:
            reasons.add("duplicate_trial" if slot else "missing_trial")
            continue
        row = slot[0]
        if row.model == model and (row.split, row.spec_hash) == expected[row.case_id]:
            grouped[row.split, row.policy].append(row)

    groups = {}
    comparisons = {}
    for split, repeats in _REPEATS.items():
        summaries = {arm: _summary(grouped[split, arm], repeats) for arm in arms}
        groups[split] = summaries
        if any(s["trials"] != _CASES[split] * repeats for s in summaries.values()):
            # Do not compare a partial arm's cost or quality with a complete arm.
            continue
        base, new = summaries[_BASELINE], summaries[candidate]
        delta = {
            key: new[key] - base[key]
            for key in (
                "all_pass",
                "successes",
                "false_rejection",
                "calls",
                "elapsed_ms",
            )
        }
        delta["tokens"] = (
            new["tokens"] - base["tokens"]
            if base["tokens"] is not None and new["tokens"] is not None
            else None
        )
        comparisons[split] = {
            "candidate_minus_baseline": delta,
            "false_rejection_increased": delta["false_rejection"] > 0,
        }
        if split == "fault":
            if any(s["successes"] != s["trials"] for s in summaries.values()):
                reasons.add("fault_failed")
            continue
        if delta["successes"] < 0:
            reasons.add(f"{split}:fewer_successes")
        if delta["all_pass"] < 0:
            reasons.add(f"{split}:fewer_all_pass")
        elif delta["all_pass"] == 0:
            if delta["tokens"] is None:
                reasons.add(f"{split}:unknown_cost")
            elif delta["tokens"] >= 0:
                reasons.add(f"{split}:no_cost_reduction")
    return {
        "eligible": not reasons,
        "reasons": sorted(reasons),
        "groups": groups,
        "comparisons": comparisons,
    }
