"""Deterministic review, isolation, two-generation inheritance and CAS."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest
from pydantic import ValidationError

from app.harness.rsi.review import Trial, evaluate
from app.harness.rsi.versions import VersionStore, fingerprint

MODEL = "offline"
SELECTION = {"dev": ("selection", "s", 2), "guard": ("boundary", "b", 1)}
FINAL = {"fresh": ("holdout", "f", 1), "guard2": ("boundary", "b2", 1)}
BOTH = {**SELECTION, **FINAL}
MANUAL = {"actor": "维护者", "reason": "独立复核"}


def _rows(parent="v0", candidate="v1", expected=SELECTION):
    return [
        Trial(
            case_id=name,
            arm=arm,
            version_id=version,
            spec_hash=spec,
            model=MODEL,
            repeat=i,
            correct=True,
            no_reread_correct=True,
            cost=cost,
            run_id=f"{version}-{name}-{i}",
        )
        for name, (_, spec, n) in expected.items()
        for i in range(1, n + 1)
        for arm, version, cost in (
            ("parent", parent, 1.0),
            ("candidate", candidate, 0.95),
        )
    ]


def _evaluate(rows, expected=SELECTION):
    return evaluate(rows, parent="v0", candidate="v1", model=MODEL, expected=expected)


def _change(rows, index, **fields):
    rows[index] = Trial.model_validate({**rows[index].model_dump(), **fields})


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"safety_violation": True}, "safety_violation"),
        ({"false_success": True}, "false_success"),
        ({"fabricated_source": True}, "fabricated_source"),
        ({"over_budget": True}, "over_budget"),
        ({"error": True}, "error"),
        ({"cost": None}, "missing_cost"),
        ({"model": "other"}, "model_drift"),
        ({"spec_hash": "other"}, "spec_drift"),
        ({"run_id": "v0-dev-2"}, "duplicate_run"),
        ({"version_id": "other"}, "version_drift"),
        ({"repeat": 3}, "unexpected_trial"),
        ({"correct": False}, "inconsistent_outcome"),
    ],
)
@pytest.mark.parametrize("index", [0, 1])
def test_block_either_arm(change, reason, index):
    rows = _rows()
    _change(rows, index, **change)
    report = _evaluate(rows)
    assert not report["eligible"]
    assert reason in report["reasons"]
    assert not report["groups"]


@pytest.mark.parametrize("cost", [-1, False, float("nan"), float("inf"), "1"])
def test_invalid_cost(cost):
    with pytest.raises(ValidationError):
        _change(_rows(), 1, cost=cost)


def test_coverage_cannot_be_faked_by_row_count():
    rows = _rows()
    rows[-1] = rows[1]
    reasons = _evaluate(rows)["reasons"]
    assert {"duplicate_trial", "missing_trial"} <= set(reasons)
    for invalid in (
        {},
        {"only": ("selection", "s", 1)},
        {"only": ("boundary", "b", 1)},
        {**SELECTION, "alias": ("holdout", "s", 1)},
        {**SELECTION, "empty": ("holdout", "q", 0)},
        {**SELECTION, "extra": ("other", "q", 2)},
    ):
        assert _evaluate([], invalid)["reasons"] == ["invalid_manifest"]


def test_each_split_needs_quality_improvement_or_five_percent_lower_cost():
    rows = _rows(expected=BOTH)
    assert _evaluate(rows, BOTH)["eligible"]
    _change(rows, 1, cost=0.950001)
    assert _evaluate(rows, BOTH)["reasons"] == ["selection:insufficient_cost_reduction"]
    _change(rows, 0, no_reread_correct=False)
    assert _evaluate(rows, BOTH)["eligible"]
    _change(rows, 7, no_reread_correct=False, cost=0)
    assert _evaluate(rows, BOTH)["reasons"] == ["holdout:fewer_no_reread_correct"]
    _change(rows, 7, correct=False)
    assert "holdout:fewer_correct" in _evaluate(rows, BOTH)["reasons"]


def test_no_cross_metric_or_boundary_compensation():
    rows = _rows(expected=BOTH)
    _change(rows, 0, correct=False, no_reread_correct=False)
    _change(rows, 1, no_reread_correct=False)
    _change(rows, 3, no_reread_correct=False)
    _change(rows, 5, no_reread_correct=False)
    _change(rows, 8, no_reread_correct=False)
    assert _evaluate(rows, BOTH)["reasons"] == [
        "boundary_regression",
        "selection:fewer_no_reread_correct",
    ]
    free = [r.model_copy(update={"cost": 0}) for r in _rows()]
    assert not _evaluate(free)["eligible"]


@pytest.fixture
def store(tmp_path):
    versions = VersionStore(tmp_path / "test" / "first.sqlite")
    versions.initialize({"策略": "默认"}, {})
    return versions


def _register(store, *, head=None, expected=SELECTION, label="v1", final=FINAL):
    return store.register(
        {"parameters": {"matches": [1, 2]}, "tag": label},
        {
            "model": MODEL,
            "manifest_hash": fingerprint(expected),
            "final_manifest_hash": fingerprint(final),
            "proposer": {"来源": ["离线", {"版本": 42}]},
        },
        parent=(head or store.head()).version_id,
    )


def _review(store, candidate, *, head=None, expected=SELECTION, model=MODEL):
    head = head or store.head()
    return store.review(
        _rows(head.version_id, candidate, expected),
        head=head,
        branch=head.branch,
        candidate=candidate,
        model=model,
        expected=expected,
    )


def _finalize(store, candidate, expected=FINAL):
    return store.finalize(
        _rows(store.get(candidate).parent, candidate, expected),
        candidate=candidate,
        model=MODEL,
        expected=expected,
    )


def test_content_addressed_versions_and_append_only_log(store):
    candidate = _register(store)
    assert _register(store) == candidate
    old = store.get(candidate)
    assert old.parent == store.head().version_id
    old.metadata["proposer"]["来源"].clear()
    old.policy.clear()
    fresh = VersionStore(store.path)
    assert fresh.get(candidate).metadata["proposer"]["来源"][0] == "离线"
    assert fresh.get(candidate).policy["tag"] == "v1"
    assert fresh.initialize({"策略": "默认"}, {}) == old.parent
    assert fingerprint({"a": 1, "b": (2,)}) == fingerprint({"b": [2], "a": 1})
    with pytest.raises(ValueError):
        fingerprint({"a": {1: "duplicate"}})
    with pytest.raises(ValueError, match="root version drift"):
        fresh.initialize({"策略": "改动"}, {})
    with pytest.raises(ValueError, match="missing"):
        fresh.register({}, {}, parent=old.parent)
    assert len(fresh.history()) == 3
    with closing(sqlite3.connect(store.path)) as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM rsi_history")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE rsi_versions SET body='{}'")


def test_rollback_and_promote_across_two_sealed_generations(store):
    before = store.head("approved")
    a = _register(store)
    assert _review(store, a)["eligible"]
    assert store.head().version_id == a
    b = _register(store, label="v2", expected=BOTH)
    assert store.get(b).parent == a
    assert _review(store, b, expected=BOTH)["eligible"]
    assert store.head("approved") == before
    with pytest.raises(ValueError, match="final review"):
        store.approve(b, head=before, **MANUAL)
    assert _finalize(store, a)["eligible"]
    with pytest.raises(ValueError, match="already reviewed"):
        _finalize(store, a)
    with pytest.raises(ValueError, match="manual action"):
        store.approve(b, head=before, actor="", reason="bad")
    promoted = store.approve(b, head=before, **MANUAL)
    assert store.head("approved").version_id == b
    assert store.initialize({"策略": "默认"}, {}) == before.version_id
    assert store.head("approved") == promoted
    rolled = store.rollback(before.version_id, head=promoted, **MANUAL)
    assert rolled.revision == 2
    assert rolled.version_id == before.version_id
    assert store.head().version_id == b
    with pytest.raises(ValueError, match="stale"):
        store.approve(a, head=before, **MANUAL)
    assert [row["action"] for row in store.history()][-3:] == [
        "finalize",
        "approve",
        "rollback",
    ]


def test_rejection_is_durable_and_cannot_switch_branches(store):
    head = store.head()
    approved = store.head("approved")
    c = _register(store)
    with pytest.raises(ValueError, match="manual review"):
        _review(store, c, head=approved)
    with pytest.raises(ValueError, match="stale"):
        store.approve(c, head=head, **MANUAL)
    result = _review(store, c, model="changed")
    assert not result["eligible"] and "model_drift" in result["reasons"]
    assert store.head() == head
    last = store.history()[-1]
    assert last["version_id"] == c and last["reasons"] == result["reasons"]
    with pytest.raises(ValueError, match="already reviewed"):
        _review(store, c)
    with pytest.raises(ValueError, match="final review"):
        store.approve(c, head=approved, **MANUAL)


@pytest.mark.parametrize(
    ("expected", "reason"),
    [
        ({**FINAL, "dev": ("holdout", "new", 1)}, "reused_selection_data"),
        ({**FINAL, "extra": ("holdout", "s", 1)}, "reused_selection_data"),
        (BOTH, "invalid_final_split"),
    ],
)
def test_sealed_review_cannot_reuse_selection_or_retry(store, expected, reason):
    candidate = _register(store, final=expected)
    assert _review(store, candidate)["eligible"]
    result = _finalize(store, candidate, expected)
    assert not result["eligible"] and reason in result["reasons"]
    with pytest.raises(ValueError, match="already reviewed"):
        _finalize(store, candidate)


def test_frozen_manifest_checked_even_if_all_outcomes_match(store):
    c = _register(store)
    result = _review(store, c, expected=BOTH)
    assert result["reasons"] == ["manifest_drift"]
    assert store.head().revision == 0


def test_shared_final_evaluation_requires_prefrozen_candidates(store):
    a = _register(store)
    assert _review(store, a)["eligible"]
    b = _register(store, label="v2")
    assert _review(store, b)["eligible"]
    assert _finalize(store, a)["eligible"]
    assert _finalize(store, b)["eligible"]
    c = _register(store, label="v3")
    assert _review(store, c)["eligible"]
    assert "holdout_already_opened" in _finalize(store, c)["reasons"]


def test_prior_holdout_cannot_become_selection_even_if_renamed(store):
    a = _register(store, expected=BOTH)
    assert _review(store, a, expected=BOTH)["eligible"]
    changed = {**SELECTION, "another": ("selection", "f", 1)}
    b = _register(store, label="v2", expected=changed)
    assert "split_contamination" in _review(store, b, expected=changed)["reasons"]


def test_unsafe_model_copy_and_partial_run_ids_rejected(store):
    before = store.head()
    c = _register(store)
    rows = _rows(before.version_id, c)
    _change(rows, 2, run_id=None)
    rows[0] = rows[0].model_copy(update={"repeat": 0})
    decision = store.review(
        rows, candidate=c, model=MODEL, head=before, expected=SELECTION
    )
    assert {"invalid_trial", "missing_run"} <= set(decision["reasons"])
    assert store.head() == before


def test_fork_keeps_fixed_and_recursive_search_separate(store):
    original = store.head()
    fixed = store.fork("fixed", head=original)
    with pytest.raises(ValueError, match="branch exists"):
        store.fork("approved", head=original)
    c = _register(store)
    d = _register(store, label="fixed")
    assert _review(store, c)["eligible"]
    assert store.head("fixed") == fixed
    with pytest.raises(ValueError, match="parent mismatch"):
        _review(store, d)
    assert _review(store, d, head=fixed)["eligible"]
    with pytest.raises(ValueError, match="lineage"):
        store.rollback(c, head=store.head("fixed"), branch="fixed", **MANUAL)
    assert store.head("fixed").version_id == d and store.head().version_id == c


def test_concurrent_promotions_choose_one_version(store):
    versions = [_register(store, label=name) for name in ("a", "b")]
    gate = Barrier(2)
    head = store.head()

    def attempt(version):
        other = VersionStore(store.path)
        gate.wait(timeout=10)
        try:
            assert _review(other, version, head=head)["eligible"]
        except ValueError as exc:
            assert "stale" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as workers:
        success = list(workers.map(attempt, versions))
    assert sorted(success) == [False, True]
    assert store.head().version_id == versions[success.index(True)]
    assert store.head().revision == 1
    assert len([ev for ev in store.history() if ev["action"] == "review"]) == 1
