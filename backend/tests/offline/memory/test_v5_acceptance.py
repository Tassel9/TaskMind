"""No provider configuration or network. Exercise the opt-in acceptance driver."""

import json

import pytest

from tests.eval.habit_v5_acceptance import CASES, compare, run


async def test_all_cases_report_boundaries_and_failed_delivery(tmp_path):
    out = tmp_path / "candidate"
    result = await run(out, v5=True)
    cases = result["cases"]
    assert set(cases) == set(CASES) and len(cases) == 30
    deferred = {"F05", "F09", "F10", "S01", "S04"}
    assert {k for k, v in cases.items() if not v["checks"]} == deferred
    for code, row in cases.items():
        if code in deferred:
            assert row["outcome"] == "not_tested"
            continue
        assert row["outcome"] == "pass", (code, row["checks"])
        assert row["coverage"] in ("full", "partial")
    assert cases["D03"]["coverage"] == cases["F03"]["coverage"] == "partial"

    def turns(code):
        raw = json.loads((out / f"{code}.json").read_text(encoding="utf8"))
        return [r for r in raw["rows"] if "prompt" in r]

    draft, first, second = turns("D03")
    assert draft["hint"] and not first["hint"] and not second["hint"]
    assert first["lineage"]["refs"] == second["lineage"]["refs"]
    assert first["lineage"]["attempts"][-1]["refs"] == {}
    failure = turns("D06")[1]
    assert failure["visible"] is False
    assert failure["lineage"]["displayed"] is None
    assert not failure["lineage"]["generated"]
    assert not failure["lineage"]["eligible"]
    with pytest.raises(FileExistsError):
        await run(out, v5=True)


def test_mismatched_suites_do_not_produce_paired_verdicts(tmp_path):
    (tmp_path / "manifest.json").write_text('{"driver":"earlier"}', encoding="utf8")
    (tmp_path / "summary.json").write_text('{"v5":false}', encoding="utf8")
    with pytest.raises(ValueError, match="matching baseline"):
        compare(tmp_path, {"driver": "new"}, {"v5": True})
