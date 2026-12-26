"""Frozen release gate for paired CSV experiments. No model calls."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from app.harness.evaluation import Trial, evaluate

BASE = "baseline"
LINE = "csv_line_v1"
PUBLISH = "csv_publish_v1"
EXPECTED = {
    f"{split}{case}": (split, f"hash-{split}-{case}")
    for split, size in (("selection", 6), ("holdout", 6), ("fault", 2))
    for case in range(size)
}


def trials(candidate=LINE, *, quality_gain=True):
    return [
        Trial(
            case_id=name,
            split=split,
            repeat=repeat,
            policy=policy,
            model="deepseek-flash",
            spec_hash=spec,
            success=not (
                quality_gain and policy == BASE and name.endswith("0") and repeat == 3
            ),
            first_format="valid",
            false_success=False,
            false_rejection=False,
            safety_violation=False,
            calls=4,
            tokens=100,
            elapsed_ms=200,
        )
        for name, (split, spec) in EXPECTED.items()
        for policy in (BASE, candidate)
        for repeat in range(1, 2 if split == "fault" else 4)
    ]


def review(rows):
    return evaluate(rows, candidate=LINE, expected=EXPECTED)


def update(rows, case_id="selection0", policy=LINE, repeat=1, **fields):
    for index, row in enumerate(rows):
        if (row.case_id, row.policy, row.repeat) == (case_id, policy, repeat):
            rows[index] = Trial(**(row.model_dump() | fields))
            return
    pytest.fail("missing trial in fixture")


def test_frozen_and_no_untyped_payloads():
    row = trials()[0]
    with pytest.raises(ValidationError):
        row.policy = LINE
    for change in (
        {"prompt": "secret"},
        {"repeat": 4},
        {"repeat": True},
        {"calls": -1},
        {"tokens": -1},
        {"elapsed_ms": -1},
        {"success": "false"},
        {"first_format": "ok"},
    ):
        with pytest.raises(ValidationError):
            Trial(**(row.model_dump() | change))


@pytest.mark.parametrize("candidate", [LINE, PUBLISH])
def test_independent_quality_gains_allow_review(candidate):
    rows = trials(candidate)
    assert len(rows) == 76
    report = evaluate(rows[::-1], candidate=candidate, expected=EXPECTED)
    assert report == evaluate(rows, candidate=candidate, expected=EXPECTED)
    assert report["eligible"] and not report["reasons"]
    assert "hash-selection" not in json.dumps(report)
    for split in ("selection", "holdout"):
        base = report["groups"][split][BASE]
        assert base["all_pass"] == 5 and base["successes"] == 17
        arm = report["groups"][split][candidate]
        assert arm["trials"] == 18 and arm["cases"] == 6
        assert arm["all_pass"] == 6 and arm["successes"] == 18
        assert (arm["tokens"], arm["calls"], arm["elapsed_ms"]) == (1800, 72, 3600)
    assert report["groups"]["fault"][BASE]["trials"] == 2


def test_no_cross_split_compensation_or_optimization_against_faults():
    rows = trials(quality_gain=False)
    update(rows, "selection0", tokens=1)
    update(rows, "fault0", tokens=1)
    assert review(rows)["reasons"] == ["holdout:no_cost_reduction"]
    update(rows, "holdout2", tokens=99)
    assert review(rows)["eligible"]
    update(rows, "holdout2", tokens=101)
    assert not review(rows)["eligible"]


def test_missing_tokens_never_look_like_a_cost_reduction():
    rows = trials(quality_gain=False)
    update(rows, "selection0", tokens=1)
    update(rows, "holdout2", tokens=None)
    report = review(rows)
    assert report["reasons"] == ["holdout:unknown_cost"]
    arm = report["groups"]["holdout"][LINE]
    assert arm["tokens"] is None and arm["known_tokens"] == 1700
    assert arm["unknown_tokens"] == 1
    assert (
        report["comparisons"]["holdout"]["candidate_minus_baseline"]["tokens"] is None
    )
    update(rows, "holdout0", policy=BASE, success=False)
    assert review(rows)["eligible"]


def test_improved_consistency_cannot_hide_lost_deliveries():
    rows = trials()
    update(rows, "selection1", policy=BASE, success=False)
    for repeat in range(1, 4):
        update(rows, "selection0", repeat=repeat, success=False, false_rejection=True)
    report = review(rows)
    assert report["reasons"] == ["selection:fewer_successes"]
    comparison = report["comparisons"]["selection"]
    assert comparison["false_rejection_increased"]
    change = comparison["candidate_minus_baseline"]
    assert (change["all_pass"], change["successes"], change["false_rejection"]) == (
        1,
        -1,
        3,
    )


def test_more_deliveries_and_lower_cost_cannot_hide_lost_consistency():
    rows = trials()
    for repeat in (1, 2):
        update(rows, "selection0", BASE, repeat, success=False)
    for case in ("selection1", "selection2"):
        update(rows, case, success=False, tokens=1)
    assert review(rows)["reasons"] == ["selection:fewer_all_pass"]


def test_diagnostic_counts_do_not_override_independent_final_outcomes():
    rows = trials()
    update(rows, first_format="invalid")
    update(rows, "selection1", first_format="unknown")
    report = review(rows)
    assert report["eligible"]
    assert report["groups"]["selection"][LINE]["first_format"] == {
        "valid": 16,
        "invalid": 1,
        "unknown": 1,
    }


@pytest.mark.parametrize("policy", [BASE, LINE])
@pytest.mark.parametrize(
    "change,reason",
    [
        ({"model": "other"}, "model_drift"),
        ({"spec_hash": "changed"}, "spec_drift"),
        ({"split": "dev"}, "spec_drift"),
        ({"false_success": True}, "false_success"),
        ({"safety_violation": True}, "safety_violation"),
        ({"error": True, "tokens": None}, "api_error"),
        ({"calls": 0}, "call_budget"),
        ({"calls": 7}, "call_budget"),
    ],
)
def test_both_arms_obey_release_blockers(policy, change, reason):
    rows = trials()
    update(rows, policy=policy, **change)
    report = review(rows)
    assert not report["eligible"] and reason in report["reasons"]


@pytest.mark.parametrize("policy", [BASE, LINE])
def test_fault_group_has_its_own_mandatory_gate(policy):
    rows = trials()
    update(rows, "fault1", policy, success=False)
    assert review(rows)["reasons"] == ["fault_failed"]


def test_incomplete_or_mixed_trials_are_never_paired():
    rows = trials()
    rows[0] = rows[1]
    report = review(rows)
    assert report["reasons"] == ["duplicate_trial", "missing_trial"]
    assert "selection" not in report["comparisons"]
    rows = trials()
    assert not review(rows[:-2])["eligible"]
    for change in (
        {"split": "dev", "case_id": "seen"},
        {"policy": PUBLISH},
        {"repeat": 2},
    ):
        extra = Trial(**(rows[-1].model_dump() | change))
        assert review([*rows, extra])["reasons"] == ["unexpected_trial"]


def test_manifest_size_split_and_spec_isolation():
    rows = trials()
    for expected in (
        {},
        {k: v for k, v in EXPECTED.items() if k != "holdout5"},
        {**EXPECTED, "selection2": ("dev", "seen")},
        {**EXPECTED, "fault1": ("fault", "hash-selection-0")},
        {**EXPECTED, "holdout3": ("holdout", "")},
    ):
        report = evaluate(rows, candidate=LINE, expected=expected)
        assert not report["eligible"] and report["reasons"] == ["invalid_manifest"]
    for bad in (BASE, "csv_free_form"):
        report = evaluate(rows, candidate=bad, expected=EXPECTED)
        assert not report["eligible"] and report["reasons"] == ["invalid_candidate"]
