"""Exercise the CSV acceptance cycle in a disposable host registry."""

import json
from types import SimpleNamespace

import pytest

from app.harness.policy import Policy, fingerprint, hint, select
from app.harness.rsi.versions import VersionStore
from app.verification import CsvSum, DeliveryRequirement
from tests.eval import rsi_csv as csv


def test_original_csv_fingerprints_and_scoped_payload_are_stable():
    original = {
        csv.BASE: "4b654bd1437066b13498661f3ca14774daf1066d072036beffaf06f0c014250e",
        Policy.LINE: "72bdbd068eb3e5f02f698849b6b6e1506e9dbcbec76611d0d49c48a147beb649",
        Policy.PUBLISH: (
            "5a7e9f4fe6e3b37daf17064e39f571770dfbe0dde04535f4af467d14d43a5542"
        ),
    }
    assert {p: fingerprint(p) for p in original} == original
    assert hint(csv.SCOPED) == hint(csv.LINE)
    assert fingerprint(csv.SCOPED) not in original.values()


@pytest.mark.parametrize("publish", [True, False, None])
def test_scoped_hint_requires_a_confirmed_publication(publish):
    req = DeliveryRequirement(
        path="out.md",
        require_write=True,
        publish=publish,
        csv_sum=CsvSum(path="in.csv", column="total"),
    )
    delivery = SimpleNamespace(
        run_id="root",
        enforce=True,
        send_requirement=True,
        plan=False,
        frozen=SimpleNamespace(
            requirement=req,
            input_version="pinned",
            root_run_id="root",
        ),
    )
    expected = csv.SCOPED if publish is True else csv.BASE
    assert select(csv.SCOPED, delivery, recovering=False) == expected
    assert select(csv.SCOPED, delivery, recovering=True) == csv.BASE
    delivery.frozen.input_version = None
    assert select(csv.SCOPED, delivery, recovering=False) == csv.BASE


async def test_two_csv_generations_and_replay(tmp_path, monkeypatch):
    folder = tmp_path / "results"
    report = await csv.verify(folder, replay=False)
    first, second = report["rounds"]
    assert report["runs"] == 42
    assert first["proposal"]["first_write"]["total_format_groups"] == 3
    assert first["review"]["eligible"]
    assert second["parent"] == first["candidate"]
    assert set(first["manifest"]).isdisjoint(second["manifest"])
    assert min(second["proposal"]["local_extra_tokens"]) > 0
    assert not second["review"]["eligible"]
    assert second["review"]["reasons"] == [
        "holdout:insufficient_cost_reduction",
        "selection:insufficient_cost_reduction",
    ]
    assert [p["actual"] for p in report["probes"]] == [csv.BASE, csv.LINE, csv.BASE]
    store = VersionStore(folder / "versions.sqlite")
    assert store.head().version_id == first["candidate"]
    assert store.get(second["candidate"]).parent == first["candidate"]
    assert store.head("approved").version_id == first["parent"]

    log = folder / "observations.jsonl"
    rows = [json.loads(line) for line in log.read_bytes().splitlines()]
    assert len({r["observation"]["root"] for r in rows}) == report["runs"]
    assert all(not r["trial"]["false_success"] for r in rows)
    for kind in ("local", "publish", "lost", "changed"):
        cases = [r for r in rows if r["kind"] == kind]
        assert {r["trial"]["policy"] for r in cases} == {csv.BASE, csv.LINE, csv.SCOPED}
        if kind == "lost":
            assert all(r["lost_copy_checked"] for r in cases)
            assert all(r["observation"]["status"] == "unknown" for r in cases)
            assert all(r["evidence"]["publish_calls"] == 1 for r in cases)
        elif kind in ("local", "changed"):
            assert all(r["evidence"]["copies"] == 0 for r in cases)
        elif kind == "publish":
            for r in cases:
                assert r["evidence"]["copies"] == int(r["trial"]["policy"] != csv.BASE)

    monkeypatch.setattr(csv, "measure", None)
    assert await csv.verify(folder, replay=True) == report
    rows[0]["evidence"]["policy_hash"] = fingerprint(csv.SCOPED)
    log.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    with pytest.raises(ValueError, match="record drift"):
        await csv.verify(folder, replay=True)
