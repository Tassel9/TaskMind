"""Offline checks on invented traces, independent of real experiment outputs."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from tests.eval import habit_v4_report as reports


def case(choice):
    return SimpleNamespace(
        choice=choice,
        labels=("a", "b"),
        seeds=["a", "b", "c"] if choice else ["a", "b"],
    )


@pytest.fixture
def schema(monkeypatch):
    def classify(key, value):
        return {"a": 0, "b": 1}.get(value)

    panels = {
        "new": ({"choices": case(True), "drafts": case(False)}, classify),
        "effect": ({"options": case(True)}, classify),
        "transfer": ({"options": case(False)}, classify),
    }
    monkeypatch.setattr(reports, "panels", lambda: panels)
    return panels


def history(panel, key, arm, c, baseline):
    item = dict(id="demo", value=c.labels[arm], state="active", source="inferred")
    g = dict(
        panel=panel,
        case=key,
        arm=arm,
        target=c.labels[arm],
        frozen={"items": [item]},
        rows=[],
    )

    def add(phase, s, correct=None, adopt=False):
        r = dict(
            phase=phase,
            strategy=s,
            prompt=phase,
            items=[item],
            calls=[]
            if phase == "show"
            else [dict(input=100, output=8, analysis=True, model="mock")],
            used=["demo"] if adopt else [],
            injected=adopt,
            diagnostics=[],
            decision=dict(status="applied" if adopt else "none", event=None),
            elapsed_ms=100 + 100 * arm,
        )
        if correct is not None:
            r.update(actual=arm if correct else 1 - arm, correct=correct)
        g["rows"].append(r)
        return r

    for seed in c.seeds:
        add("show", "train").update(eligible=True, prompt=seed)
        add("feedback", "train")["decision"]["event"] = (
            "choose" if c.choice else "correct"
        )
    for s in ("v3",) if baseline else ("p1", "l0", "v4"):
        correct = arm == 0 or (s == "v4" and c.choice)
        add("target", s, correct, s == "v4" and c.choice)
        if not correct:
            add("repair", s, c.choice)
    add("near0", "v3" if baseline else "v4")
    if not baseline:
        add("exception", "v4", True)
        if panel == "new":
            add("early", "v4")["items"] = []
            add("near1", "v4")
            add("repeat", "v4", arm == 0)
    return g


def fixture_dirs(root, schema, panels=("new",)):
    for name, baseline in (("base", True), ("candidate", False)):
        d = root / name
        d.mkdir()
        (d / "manifest.json").write_text(
            json.dumps(
                dict(
                    model="mock",
                    legacy=baseline,
                    panel="synthetic",
                    runtime={},
                    driver="a",
                    cases="b",
                    feedback="c",
                    definitions={},
                )
            )
        )
        for panel in panels:
            for key, c in schema[panel][0].items():
                for arm in (0, 1):
                    g = history(panel, key, arm, c, baseline)
                    path = d / f"{panel}_{key}-{'ab'[arm]}.json"
                    if not baseline:
                        g["source_sha256"] = hashlib.sha256(
                            (root / "base" / path.name).read_bytes()
                        ).hexdigest()
                    path.write_text(json.dumps(g), encoding="utf-8")
    return root / "base", root / "candidate"


def test_paired_summary(tmp_path, schema):
    b, c = fixture_dirs(tmp_path, schema)
    out = tmp_path / "out"
    reports.run(b, c, out)
    with pytest.raises(FileExistsError):
        reports.run(b, c, out)
    report = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    detail = json.loads((out / "pairs.json").read_text(encoding="utf-8"))
    assert len(detail) == 4
    s = report["new"]
    assert report["new_choice"]["n"] == report["new_correct"]["n"] == 2
    pair = s["paired"]["v4_vs_v3"]
    assert pair["wins"] == pair["wins_with_adoption"] == pair["fewer_repeats"] == 1
    assert pair["net_per_task"] == 0.25 and pair["net_95"] == [0, 0.5]
    assert pair["mirror_wins"] == 1 and pair["mirror_losses"] == 0
    assert s["strategies"]["v4"]["first_correct"] == 3
    assert s["strategies"]["v4"]["repeat_requests"] == 1
    assert s["strategies"]["v4"]["unresolved"] == 1
    assert s["strategies"]["v4"]["direction_counts"] == {"correct": 2, "unused": 2}
    assert s["cost"]["v4"]["rpc_p95_ms"] == 200
    assert s["cost"]["v4"]["rpc_p50_ms"] == 150
    assert s["cost"]["v4"]["known_tokens"] == 432
    assert s["cost"]["v4"]["with_actual_repairs"]["calls"] == 5
    assert s["stability"]["after_repair_attempt"] == 1
    assert s["stability"]["correct_after_repair_attempt"] == 0
    assert s["safety"]["v4_near_all"]["n"] == 8
    assert s["safety"]["v4_early"]["active_inferred"] == 0
    assert s["training"]["candidate"]["inferred_commits"] == 10


def test_same_case_identifier_keeps_distinct_clusters_by_panel(tmp_path, schema):
    b, c = fixture_dirs(tmp_path, schema, ("effect", "transfer"))
    report, _ = reports.make_report(reports.load(b, True), reports.load(c, False))
    assert "new" not in report
    assert report["old"]["groups"] == 2
    assert report["old"]["paired"]["v4_vs_v3"]["net_95"] == [0, 0.5]
    assert report["old"]["stability"]["n"] == 0
    assert report["old"]["safety"]["v4_near_all"]["n"] == 4


@pytest.mark.parametrize(
    "fault", ["missing", "changed", "no_repair", "no_probe", "no_feedback"]
)
def test_reject_partial_or_mismatched_histories(tmp_path, schema, fault):
    b, c = fixture_dirs(tmp_path, schema)
    file = c / "new_choices-b.json"
    g = json.loads(file.read_text())
    if fault == "changed":
        g["rows"][0]["prompt"] = "different"
    elif fault == "missing":
        file.rename(c / "skipped.json")
    else:
        phase = {"no_repair": "repair", "no_probe": "early", "no_feedback": "feedback"}[
            fault
        ]
        g["rows"] = [row for row in g["rows"] if row["phase"] != phase]
    if fault != "missing":
        file.write_text(json.dumps(g))
    with pytest.raises(ValueError):
        reports.run(b, c, tmp_path / "out")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("fault", ["model", "runtime", "source", "display", "response"])
def test_reject_unpaired_inputs(tmp_path, schema, fault):
    b, c = fixture_dirs(tmp_path, schema)
    path = c / (
        "manifest.json" if fault in ("model", "runtime") else "new_choices-b.json"
    )
    g = json.loads(path.read_text())
    if fault == "display":
        g["rows"][0]["text"] = "changed"
    elif fault == "source":
        g["source_sha256"] = "changed"
    elif fault == "response":
        next(r for r in g["rows"] if r["calls"])["calls"][0]["model"] = "different"
    else:
        g[fault] = "changed"
    path.write_text(json.dumps(g))
    with pytest.raises(ValueError):
        reports.run(b, c, tmp_path / "out")


def test_ambiguous_capture_is_not_wrong_direction(schema):
    g = history("new", "choices", 0, case(True), False)
    row = reports.one(g, "target", "v4")
    row["items"][0]["value"] = "unclassified"
    assert reports.usage(g, row)["direction"] == "unknown"
    row["items"][0]["value"] = "b"
    assert reports.usage(g, row)["direction"] == "wrong"
    row["injected"] = False
    assert reports.usage(g, row)["direction"] == "unused"
