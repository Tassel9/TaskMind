"""Read-only checks for archived search events and sealed review replay."""

import json
from types import SimpleNamespace

import pytest

from app.harness.rsi.review import Trial
from app.harness.rsi.versions import VersionStore, fingerprint
from tests.eval import rsi_replay as replay


def _registry(path, *, finalized):
    store = VersionStore(path)
    parent = store.initialize({"depth": 1}, {})
    dev = {"pre": ("selection", "a", 1), "risk": ("boundary", "b", 1)}
    sealed = {"post": ("holdout", "c", 1), "guard": ("boundary", "d", 1)}
    child = store.register(
        {"depth": 2},
        {
            "model": "script",
            "manifest_hash": fingerprint(dev),
            "final_manifest_hash": fingerprint(sealed),
        },
        parent=parent,
    )

    def rows(manifest):
        return [
            Trial(
                case_id=name,
                arm=arm,
                version_id=vid,
                spec_hash=spec,
                run_id=f"{name}-{arm}",
                model="script",
                cost=1,
                correct=arm == "candidate",
                no_reread_correct=arm == "candidate",
            )
            for name, (_, spec, _) in manifest.items()
            for arm, vid in (("parent", parent), ("candidate", child))
        ]

    store.review(
        rows(dev), candidate=child, expected=dev, model="script", head=store.head()
    )
    if finalized:
        store.finalize(rows(sealed), candidate=child, expected=sealed, model="script")
    return SimpleNamespace(store=store), child, sealed, rows(sealed)


@pytest.mark.parametrize("exists", [False, True])
def test_missing_finalization_is_never_repaired(tmp_path, monkeypatch, exists):
    original = tmp_path / "lineage.sqlite"
    _registry(original, finalized=exists)
    rebuilt, child, tasks, trials = _registry(
        tmp_path / "scratch.sqlite", finalized=False
    )
    report = {"rows": 4, "requests": 4, "reviews": {}, "sha256": "test"}
    (tmp_path / "sealed_review.json").write_text(json.dumps(report), "utf-8")
    (tmp_path / "runlock.json").write_text("{}", "utf-8")
    before = original.read_bytes()

    def check(folder, arms, store):
        assert store.path == rebuilt.store.path
        store.finalize(trials, candidate=child, expected=tasks, model="script")
        replay.rsi_final.freeze(folder / "sealed_review.json", report)

    monkeypatch.setattr(replay.rsi_final, "audit", check)
    if exists:
        result = replay._sealed_replay(tmp_path, {}, rebuilt)
        assert result["finalized"] == 1
    else:
        with pytest.raises(ValueError, match="Missing or extra history events"):
            replay._sealed_replay(tmp_path, {}, rebuilt)
    assert original.read_bytes() == before


def test_stale_head_and_reuse_of_input_registry_are_refused(tmp_path):
    rebuilt, *_ = _registry(tmp_path / "scratch.sqlite", finalized=True)
    source = tmp_path / "lineage.sqlite"
    env, child, *_ = _registry(source, finalized=True)
    env.store.approve(
        child, head=env.store.head("approved"), actor="test", reason="exercise drift"
    )
    # Keep the event count fixed to exercise the independent pointer check.
    rebuilt.store.rollback(
        rebuilt.store.get(child).parent,
        head=rebuilt.store.head(),
        actor="test",
        reason="exercise drift",
        branch="experiment",
    )
    with pytest.raises(ValueError, match="registry heads"):
        replay._check_history(tmp_path, rebuilt, complete=True)
    (tmp_path / "sealed_review.json").write_text("{}", "utf-8")
    (tmp_path / "runlock.json").write_text("{}", "utf-8")
    with pytest.raises(ValueError, match="separate registry"):
        replay._sealed_replay(tmp_path, {}, env)


def test_sealed_review_requires_both_files_and_matching_lock(tmp_path):
    assert not replay._check_lock(tmp_path, {}, "selection", sealed=False)
    with pytest.raises(ValueError, match="Missing completed"):
        replay._check_lock(tmp_path, {}, "selection", sealed=True)
    (tmp_path / "sealed_review.json").write_text("{}", "utf-8")
    for strict in (False, True):
        with pytest.raises(ValueError, match="Missing run lock"):
            replay._check_lock(tmp_path, {}, "selection", sealed=strict)
    (tmp_path / "runlock.json").write_text("{}", "utf-8")
    with pytest.raises(ValueError, match="Drift: run lock"):
        replay._check_lock(tmp_path, {}, "selection", sealed=True)
