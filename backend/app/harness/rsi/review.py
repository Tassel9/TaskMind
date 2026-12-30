"""Compare a candidate with contemporaneous runs of its actual parent."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Manifest = Mapping[str, tuple[str, str, int]]  # case -> split, spec hash, repeats
_ARMS = ("parent", "candidate")
_QUALITY = ("correct", "no_reread_correct")
_BLOCKERS = (
    "safety_violation",
    "false_success",
    "fabricated_source",
    "over_budget",
    "error",
)


class Trial(BaseModel):
    """Host-verified outcome. Cost is the whole run in a common frozen unit."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        allow_inf_nan=False,
        revalidate_instances="always",
    )
    case_id: str = Field(min_length=1)
    arm: Literal["parent", "candidate"]
    version_id: str = Field(min_length=1)
    spec_hash: str = Field(min_length=1)
    model: str = Field(min_length=1)
    repeat: int = Field(default=1, ge=1)
    correct: bool
    no_reread_correct: bool
    cost: int | float | None = Field(ge=0)
    safety_violation: bool = False
    false_success: bool = False
    fabricated_source: bool = False
    over_budget: bool = False
    error: bool = False
    run_id: str | None = Field(default=None, min_length=1)


def _valid_manifest(expected: Manifest) -> bool:
    if not isinstance(expected, Mapping):
        return False
    splits, specs = set(), set()
    for name, slot in expected.items():
        if not isinstance(slot, (tuple, list)) or len(slot) != 3:
            return False
        split, spec, repeats = slot
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(spec, str)
            or not spec.strip()
            or spec in specs
            or split not in ("selection", "holdout", "boundary")
            or type(repeats) is not int
            or repeats < 1
        ):
            return False
        specs.add(spec)
        splits.add(split)
    return "boundary" in splits and len(splits) > 1


def _cost(rows: list[Trial]) -> Decimal:
    return sum((Decimal(str(row.cost)) for row in rows), Decimal(0))


def _summary(rows: list[Trial]) -> dict:
    return {
        "trials": len(rows),
        "correct": sum(r.correct for r in rows),
        "no_reread_correct": sum(r.no_reread_correct for r in rows),
        "cost": float(_cost(rows)),
    }


def evaluate(
    trials: Sequence[Trial],
    *,
    parent: str,
    candidate: str,
    model: str,
    expected: Manifest,
) -> dict:
    """Gate each main split separately. Check boundary regressions pair by pair."""
    reasons: set[str] = set()
    groups, comparisons = {}, {}
    if not _valid_manifest(expected):
        reasons.add("invalid_manifest")
    if not parent.strip() or not candidate.strip() or parent == candidate:
        reasons.add("invalid_versions")
    if not model.strip():
        reasons.add("invalid_model")
    if reasons:
        return dict(eligible=False, reasons=sorted(reasons), groups={}, comparisons={})

    versions = {"parent": parent, "candidate": candidate}
    slots: dict[tuple[str, int, str], Trial] = {}
    grouped: dict[tuple[str, str], list[Trial]] = defaultdict(list)
    runs: set[str] = set()
    counts: Counter[str] = Counter()
    for split, _, n in expected.values():
        counts[split] += n
    for item in trials:
        # model_copy(update=...) can bypass validation on a frozen model.
        if not isinstance(item, Trial):
            reasons.add("invalid_trial")
            continue
        try:
            row = Trial.model_validate(item)
        except ValueError:
            reasons.add("invalid_trial")
            continue
        reasons.update(flag for flag in _BLOCKERS if getattr(row, flag))
        if row.cost is None:
            reasons.add("missing_cost")
        if row.no_reread_correct and not row.correct:
            reasons.add("inconsistent_outcome")
        if row.run_id is not None:
            if row.run_id in runs or not row.run_id.strip():
                reasons.add("duplicate_run")
            runs.add(row.run_id)
        slot = expected.get(row.case_id)
        if slot is None or row.repeat > slot[2]:
            reasons.add("unexpected_trial")
            continue
        split, spec, _ = slot
        if row.model != model:
            reasons.add("model_drift")
        if row.spec_hash != spec:
            reasons.add("spec_drift")
        if row.version_id != versions[row.arm]:
            reasons.add("version_drift")
        key = (row.case_id, row.repeat, row.arm)
        if key in slots:
            reasons.add("duplicate_trial")
            continue
        slots[key] = row
        grouped[split, row.arm].append(row)

    # Only legal, distinct slots were inserted. Equal size implies full coverage.
    if len(slots) != 2 * sum(counts.values()):
        reasons.add("missing_trial")
    if runs and any(r.run_id is None for r in slots.values()):
        reasons.add("missing_run")
    if reasons:
        return dict(eligible=False, reasons=sorted(reasons), groups={}, comparisons={})

    for split in sorted(counts):
        groups[split] = {arm: _summary(grouped[split, arm]) for arm in _ARMS}
        old, new = (groups[split][arm] for arm in _ARMS)
        delta = {key: new[key] - old[key] for key in _QUALITY}
        before, after = (_cost(grouped[split, arm]) for arm in _ARMS)
        comparisons[split] = {**delta, "cost": float(after - before)}
        if split == "boundary":
            for base in grouped[split, "parent"]:
                other = slots[base.case_id, base.repeat, "candidate"]
                if any(getattr(base, k) > getattr(other, k) for k in _QUALITY):
                    reasons.add("boundary_regression")
            continue
        for metric, change in delta.items():
            if change < 0:
                reasons.add(f"{split}:fewer_{metric}")
        if not any(delta.values()) and (before <= 0 or after * 100 > before * 95):
            reasons.add(f"{split}:insufficient_cost_reduction")

    return dict(
        eligible=not reasons,
        reasons=sorted(reasons),
        groups=groups,
        comparisons=comparisons,
    )
