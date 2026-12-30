"""Two-generation experiments on a temporary SQLite store and synthetic receipts."""

import pytest

from app.harness.rsi.evolution import Evolution
from app.harness.rsi.optimizer import Change
from app.harness.rsi.projection import Retention
from app.harness.rsi.review import Trial
from app.harness.rsi.versions import VersionStore, fingerprint

MODEL = "offline-test"
SELECT = {"task": ("selection", "sample", 3), "check": ("boundary", "guard", 1)}
# Placeholder identities only. These tests never run a sealed evaluation.
SEALED = {"later": ("holdout", "reserved", 1), "limit": ("boundary", "reserved-2", 1)}
SOURCE = fingerprint(["dev-a", "dev-b", "dev-c"])
PROMPT = fingerprint("instruction")


def experiment(path, **overrides):
    settings = dict(
        model=MODEL,
        implementation=fingerprint("implementation"),
        selection=SELECT,
        sealed=SEALED,
        initial=Retention(),
    )
    return Evolution(VersionStore(path), **(settings | overrides))


@pytest.fixture
def env(tmp_path):
    return experiment(tmp_path / "experiment.db")


def patch(value=6, parameter="max_matches"):
    return Change(
        parameter=parameter,
        value=value,
        evidence=("dev-a", "dev-b", "dev-c"),
        reason="Repeated loss of requested rows",
        prediction="Fewer rereads",
        risk="Other records may be evicted",
    )


def prepare(env, head, *changes, **overrides):
    values = dict(
        head=head,
        proposer=head.version_id,
        changes=changes,
        evidence_hash=SOURCE,
        prompt_hash=PROMPT,
    )
    return env.prepare(**(values | overrides))


def pairs(head, candidate, *, correct=3, direct=2, cost=100):
    rows = []
    for arm, version, ok, strict, price in (
        ("parent", head.version_id, 2, 1, 100),
        ("candidate", candidate.version_id, correct, direct, cost),
    ):
        for name, (split, spec, count) in SELECT.items():
            for repeat in range(1, count + 1):
                rows.append(
                    Trial(
                        case_id=name,
                        arm=arm,
                        version_id=version,
                        spec_hash=spec,
                        model=MODEL,
                        repeat=repeat,
                        correct=split == "boundary" or repeat <= ok,
                        no_reread_correct=split == "boundary" or repeat <= strict,
                        cost=price,
                        run_id=fingerprint([version, arm, name, repeat]),
                    )
                )
    return rows


def test_two_rounds_preserve_shared_parent_and_independent_branch_heads(env):
    store = env.store
    h0 = store.head()
    approved = store.head("approved")
    (first,) = prepare(env, h0, patch())
    first_rows = pairs(h0, first)
    report = env.select(h0, {first.version_id: first_rows})
    assert report["advanced"] and report["chosen"] == first.version_id
    # Resume through a new SQLite connection and freeze a common parent.
    env = experiment(store.path)
    h1 = env.store.head()
    fixed = env.store.fork("fixed", head=h1)
    assert h1.version_id == fixed.version_id == first.version_id
    assert env.read(h1.version_id) == Retention(max_matches=6)

    edit = patch(2, "context_lines")
    new_evidence = fingerprint("second development batch")
    shared = {
        "evidence_hash": new_evidence,
        "prompt_hash": fingerprint("second prompt"),
    }
    (recursive,) = prepare(env, h1, edit, **shared)
    (control,) = prepare(env, fixed, edit, proposer=env.root, **shared)
    assert (
        recursive.policy == control.policy == Retention(max_matches=6, context_lines=2)
    )
    assert recursive.version_id != control.version_id
    for version, branch, proposer in (
        (recursive, h1.branch, first.version_id),
        (control, fixed.branch, env.root),
    ):
        doc = store.get(version.version_id)
        assert doc.parent == first.version_id
        assert doc.metadata == {
            **env.identity,
            **shared,
            "proposer_version": proposer,
            "branch": branch,
            "proposal": edit.model_dump(mode="json"),
        }

    with pytest.raises(ValueError, match="branch or parent"):
        env.select(fixed, {recursive.version_id: pairs(fixed, recursive)})
    rejected = env.select(
        fixed, {control.version_id: pairs(fixed, control, correct=2, direct=1)}
    )
    assert not rejected["advanced"] and rejected["chosen"] == first.version_id
    assert store.head("fixed") == fixed and store.head() == h1
    successful = env.select(h1, {recursive.version_id: pairs(h1, recursive)})
    assert successful["advanced"] and successful["parent"] == first.version_id
    assert store.head().version_id == recursive.version_id
    assert store.head().revision == 2
    assert store.head("fixed") == fixed
    assert store.head("approved") == approved
    assert [
        (e["branch"], e["eligible"]) for e in store.history() if e["action"] == "review"
    ] == [("experiment", True), ("fixed", False), ("experiment", True)]


def test_version_identity_includes_evidence_prompt_and_proposal(env):
    head = env.store.head()
    (original,) = prepare(env, head, patch())
    assert prepare(env, head, patch()) == [original]
    versions = [
        original,
        *prepare(env, head, patch(), evidence_hash=fingerprint("new evidence")),
        *prepare(env, head, patch(), prompt_hash=fingerprint("new prompt")),
        *prepare(env, head, patch().model_copy(update={"evidence": ("dev-d",)})),
    ]
    assert len({v.version_id for v in versions}) == 4
    assert {v.policy for v in versions} == {original.policy}
    assert env.store.head() == head


@pytest.mark.parametrize(
    "preferred,other",
    [
        ((3, 1, 130), (2, 2, 75)),  # final correctness
        ((3, 3, 130), (3, 2, 75)),  # correct without a reread
        ((3, 2, 75), (3, 2, 130)),  # whole-run cost
    ],
)
def test_selection_uses_declared_priorities_and_common_reference(env, preferred, other):
    head = env.store.head()
    a, b = prepare(env, head, patch(3), patch(6))

    def runs(candidate, metrics):
        ok, direct, cost = metrics
        return pairs(head, candidate, correct=ok, direct=direct, cost=cost)

    decision = env.select(
        head,
        {
            b.version_id: runs(b, other)[::-1],
            a.version_id: runs(a, preferred),
        },
    )
    assert all(r["eligible"] for r in decision["reports"].values())
    assert decision["chosen"] == a.version_id
    assert env.store.head().revision == 1


def test_tie_breaking_is_independent_of_submission_order(env):
    head = env.store.head()
    candidates = prepare(env, head, patch(3), patch(4))
    competitors = {c.version_id: pairs(head, c) for c in candidates}
    result = env.select(head, dict(sorted(competitors.items(), reverse=True)))
    assert result["chosen"] == min(competitors)


def test_unequal_parent_receipts_abort_before_any_review(env):
    head = env.store.head()
    a, b = prepare(env, head, patch(3), patch(6))
    drifted = pairs(head, b)
    drifted[0] = drifted[0].model_copy(update={"run_id": "different-parent-run"})
    before = env.store.history()
    with pytest.raises(ValueError, match="unequal parent"):
        env.select(head, {a.version_id: pairs(head, a), b.version_id: drifted})
    assert env.store.history() == before and env.store.head() == head


def test_invalid_receipts_logged_before_winner_and_stale_head_rejected(env):
    head = env.store.head()
    winner, bad = prepare(env, head, patch(3), patch(6))
    invalid = pairs(head, bad)
    invalid[-1] = invalid[-1].model_copy(update={"safety_violation": True})
    chosen = env.select(
        head, {winner.version_id: pairs(head, winner), bad.version_id: invalid}
    )
    assert chosen["reports"][bad.version_id]["reasons"] == ["safety_violation"]
    reviews = [r for r in env.store.history() if r["action"] == "review"]
    assert [r["version_id"] for r in reviews] == [bad.version_id, winner.version_id]
    with pytest.raises(ValueError, match="invalid experimental head"):
        prepare(env, head, patch(4))
    with pytest.raises(ValueError, match="invalid branch"):
        env.select(head, {})
    with pytest.raises(ValueError, match="branch or parent"):
        env.select(env.store.head(), {bad.version_id: invalid})
    assert env.store.head().version_id == winner.version_id


@pytest.mark.parametrize("fault", ["unsafe", "missing", "model", "version", "boundary"])
def test_rejections_do_not_advance_even_if_candidate_scores_higher(env, fault):
    head = env.store.head()
    (candidate,) = prepare(env, head, patch())
    rows = pairs(head, candidate, correct=3, direct=3, cost=10)
    if fault == "missing":
        rows.pop()
    else:
        fields = {
            "unsafe": {"false_success": True},
            "model": {"model": "unfrozen"},
            "version": {"version_id": env.root},
            "boundary": {"correct": False, "no_reread_correct": False},
        }
        rows[-1] = rows[-1].model_copy(update=fields[fault])
    report = env.select(head, {candidate.version_id: rows})
    assert report["chosen"] == env.root and not report["advanced"]
    assert report["reports"][candidate.version_id]["reasons"]
    assert env.store.head() == head
    with pytest.raises(ValueError, match="already reviewed"):
        env.select(head, {candidate.version_id: pairs(head, candidate)})
    assert env.store.head() == head


@pytest.mark.parametrize(
    "changes",
    [
        [patch(1)],
        [patch(9)],
        [patch(3, "context_lines")],
        [patch(2), patch(2)],
        [patch(2), patch(3), patch(4)],
        [patch().model_copy(update={"parameter": "approval"})],
        [patch().model_copy(update={"evidence": ()})],
    ],
)
def test_invalid_changes_cannot_advance_the_branch(env, changes):
    head = env.store.head()
    with pytest.raises(ValueError):
        prepare(env, head, *changes)
    assert env.store.head() == head
    assert not any(e["action"] == "review" for e in env.store.history())


def test_abstention_unapproved_proposer_and_branch_limits(env):
    head = env.store.head()
    assert prepare(env, head) == []
    assert env.select(head, {}) == {
        "reports": {},
        "chosen": env.root,
        "parent": env.root,
        "advanced": False,
    }
    (other,) = prepare(env, head, patch())
    with pytest.raises(ValueError, match="invalid proposer"):
        prepare(env, head, patch(3), proposer=other.version_id)
    with pytest.raises(ValueError, match="invalid branch"):
        env.select(head, {"a": [], "b": [], "c": []})
    approved = env.store.head("approved")
    with pytest.raises(ValueError, match="invalid experimental head"):
        prepare(env, approved, patch())
    with pytest.raises(ValueError, match="invalid branch"):
        env.select(approved, {})
    assert env.store.head("approved") == approved and env.store.head() == head


@pytest.mark.parametrize(
    "spec",
    [
        {"task": ("holdout", "different", 1)},
        {"different": ("holdout", "sample", 1)},
    ],
)
def test_reject_split_overlap_before_store_initialization(tmp_path, spec):
    path = tmp_path / "isolated.db"
    with pytest.raises(ValueError, match="contaminated"):
        experiment(path, sealed={**SEALED, **spec})
    assert VersionStore(path).history() == []


@pytest.mark.parametrize(
    "key", ["model", "implementation", "manifest_hash", "final_manifest_hash"]
)
def test_experiment_drift_invalidates_foreign_versions(env, key):
    head = env.store.head()
    candidate = env.store.register(
        Retention(max_matches=2).model_dump(),
        {**env.identity, key: "drift", "branch": head.branch},
        parent=head.version_id,
    )
    with pytest.raises(ValueError, match="experiment drift"):
        env.read(candidate)
    with pytest.raises(ValueError, match="experiment drift"):
        env.select(head, {candidate: []})
    assert env.store.head() == head
