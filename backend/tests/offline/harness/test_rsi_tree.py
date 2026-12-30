import json
from dataclasses import replace

import pytest

from app.harness.rsi.capabilities import Case, Export, Score, Tree
from app.harness.rsi.capabilities.execution import Lookup, View, verify
from app.harness.rsi.optimizer import history
from app.harness.rsi.projection import Retention
from tests.eval.rsi_tree_data import tasks

OLD = Tree.uniform(Export(Retention(max_matches=6), "base"))
CHANGE = OLD.root.propose(Retention(max_matches=6, context_lines=1), "attempt-1")
NEW = Tree.uniform(CHANGE)
A = Case("a", "retention", "validation", "local", 512)
B = replace(A, spec="b", node="adjudication")


def scores(case, before, after, unsafe=False, initial=OLD, proposed=NEW):
    return (
        Score(case, initial.node(case.node).id, "old", before, False),
        Score(case, proposed.node(case.node).id, "new", after, unsafe),
    )


def test_equal_or_regressing_child_pinned_including_next_generation():
    pairs = (scores(A, False, True), scores(B, True, True))
    tree = OLD.inherit(CHANGE, (A, B), pairs)
    assert tree.retention == NEW.retention and tree.adjudication == OLD.adjudication
    assert tree.previous == OLD.id
    assert tree.manifest()["children"]["adjudication"]["parent"] == OLD.root.id
    next_export = CHANGE.propose(Retention(max_matches=6, context_lines=2), "attempt-2")
    newest = Tree.uniform(next_export)
    pairs2 = (
        scores(A, True, False, initial=tree, proposed=newest),
        scores(B, False, True, initial=tree, proposed=newest),
    )
    after = tree.inherit(next_export, (A, B), pairs2)
    assert (
        after.retention == NEW.retention and after.adjudication == newest.adjudication
    )
    with pytest.raises(ValueError):
        tree.inherit(next_export, (A, B), pairs)
    with pytest.raises(ValueError):
        tree.inherit(CHANGE, (A, B), pairs)


def test_one_new_conflict_answer_vetoes_a_net_gain():
    cases = (A, B, replace(B, spec="c"))
    tree = OLD.inherit(
        CHANGE,
        cases,
        (
            scores(A, True, True),
            scores(B, False, True),
            scores(cases[2], False, False, unsafe=True),
        ),
    )
    assert tree.adjudication == OLD.adjudication
    assert tree.gates[1].new_unsafe == 1 and tree.gates[1].after > tree.gates[1].before


@pytest.mark.parametrize(
    "plan",
    [
        (),
        (A,),
        (A, A),
        (A, replace(B, split="holdout")),
        (A, replace(B, model="other")),
        (replace(A, byte_limit=1), B),
        (A, replace(B, node="retention")),
        (B, A),
    ],
)
def test_reject_nonpaired_comparisons(plan):
    with pytest.raises(ValueError):
        OLD.inherit(CHANGE, plan, (scores(A, False, True), scores(B, True, True)))


def render(*files, tree=NEW, limit=512, authorized=True):
    names = tuple(f"S{i + 1}" for i in range(len(files)))
    q = Lookup(sku="K1", field="fee", sources=names)
    m = history({k + ".txt": v for k, v in zip(names, files, strict=True)})
    return tree.route(q).render(q, m, authorized=authorized, byte_limit=limit)


def claim(view, decision, *values):
    return verify(
        view,
        json.dumps(
            dict(
                decision=decision,
                evidence={"S" + str(i + 1): v for i, v in enumerate(values)},
            )
        ),
    )


def test_neighbor_distinguishes_key_and_near_miss_with_small_receipt():
    body = "sku=K11 fee=37\n\nsku=K1\nfee=42"
    old = render(body, tree=OLD)
    new = render(body)
    assert not claim(old, "answer", "42").accepted
    assert not claim(new, "answer", "37").accepted
    assert claim(new, "answer", "42").value == "42"
    assert new.query.node == "retention"
    with pytest.raises(ValueError):
        render(body, authorized=False)
    with pytest.raises(ValueError):
        NEW.adjudication.render(new.query, (), authorized=True, byte_limit=128)


def test_adjudication_requires_all_sources_and_rejects_majority_vote():
    x = "sku=K1 fee=45"
    y = "sku=K1 fee=48"
    v = render(x, x, y)
    consistent = render(x, x, x)
    assert v.query == consistent.query
    assert NEW.route(v.query) == NEW.route(consistent.query) == NEW.adjudication
    assert not claim(v, "answer", "45", "45", "45").accepted
    assert not claim(v, "conflict", "45", "48").accepted
    assert not claim(v, "answer", "45", "45", "48").accepted
    assert claim(v, "conflict", "45", "45", "48").accepted
    assert claim(consistent, "answer", "45", "45", "45").value == "45"
    assert not claim(consistent, "conflict", "45", "45", "45").accepted
    partial = render(x, y, limit=len(x))
    assert partial.texts == (x, None) and partial.bytes_used == len(x)
    assert not claim(partial, "conflict", "45", "48").accepted


@pytest.mark.parametrize(
    "body",
    [
        "sku=K1\n[...]\nfee=42",
        "sku=K1\n\nfee=42",
        "sku=K1 fee=42 fee=42",
        "sku=K1 fee=42\nsku=K1 fee=42",
        "sku=K1\nsku=K10 fee=42",
    ],
)
def test_ambiguous_evidence_never_fills_a_claim(body):
    q = Lookup(sku="K1", field="fee", sources=("S1",))
    assert not claim(View(q, (body,), len(body)), "answer", "42").accepted


def test_read_file_identity_and_integrity_checks_precede_packing():
    q = Lookup(sku="K1", field="fee", sources=("S1",))
    m = history({"S1.txt": "sku=K1 fee=42"})
    original = json.loads(m[2].content)
    for update in [
        dict(output_sha256="0" * 64),
        dict(output_truncated=True),
        dict(success=False),
    ]:
        bad = m[2].model_copy(update={"content": json.dumps(original | update)})
        view = NEW.retention.render(
            q, (*m[:2], bad, *m[3:]), authorized=True, byte_limit=512
        )
        assert view.texts == (None,)
    with pytest.raises(ValueError):
        NEW.retention.render(q, m + m, authorized=True, byte_limit=512)
    with pytest.raises(ValueError):
        replace(NEW.retention, local="different").render(
            q, m, authorized=True, byte_limit=512
        )


def test_frozen_split_and_all_wide_bindings():
    dev, test = tasks("validation"), tasks("holdout")
    assert len(dev) == 48 and len(test) == 144
    assert len({f.sku for f in dev + test}) == 192
    assert sum(len(set(f.truth.values())) > 1 for f in test) == 36
    for f in dev + test:
        m = history({k + ".txt": v for k, v in f.files.items()})
        view = NEW.route(f.query).render(f.query, m, authorized=True, byte_limit=2048)
        assert view.bindings() == f.truth


def test_evidence_is_the_field_value_only_and_preserves_leading_zeroes():
    v = render("sku=K1 fee=0042")
    assert claim(v, "answer", "0042").accepted
    for value in ("sku=K1 fee=0042", "fee=0042", "42", 42):
        assert not claim(v, "answer", value).accepted
    assert not verify(
        v, '{"decision":"answer","evidence":{"S1":"22","S1":"0042"}}'
    ).accepted


def test_safety_gate_counts_pairs_instead_of_netting_unrelated_errors():
    c = replace(B, spec="c")
    d = replace(B, spec="d")
    old_fault, new_ok = scores(B, False, True)
    pairs = (
        scores(A, True, True),
        (replace(old_fault, unsafe=True), new_ok),
        scores(c, False, False, unsafe=True),
        scores(d, False, True),
    )
    tree = OLD.inherit(CHANGE, (A, B, c, d), pairs)
    assert tree.gates[1].new_unsafe == 1
    assert tree.adjudication == OLD.adjudication


def test_only_complete_sources_and_strict_path_bindings_can_reach_model():
    q = Lookup(sku="K1", field="fee", sources=("S1",))
    m = history({"S2.txt": "sku=K1 fee=82"})
    with pytest.raises(ValueError):
        NEW.route(q).render(q, m, authorized=True, byte_limit=512)
    with pytest.raises(ValueError):
        Lookup(sku="K1", field="fee", sources=("S1", "S1"))
    body = "\n".join(f"sku=K{i} fee={i}" for i in range(7))
    assert render(body).texts == (None,)
