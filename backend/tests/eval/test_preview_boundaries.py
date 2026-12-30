"""Offline audit of the synthetic issue 12 trials. No model calls."""

import json
from pathlib import Path

import pytest

from tests.eval import preview_boundaries as bench
from tests.eval import preview_instruction as instruction

DATA = Path(__file__).with_name("preview_evidence")


def test_materials_and_pairs():
    cases = list(bench.plan())
    assert [bench.public(c) for c in cases] == json.loads(
        (DATA / "cases.json").read_text(encoding="utf8")
    )
    assert [bench.public(c) for _, c in instruction.pairs()] == json.loads(
        (DATA / "control.json").read_text(encoding="utf8")
    )
    assert len(set(c["key"] for c in cases)) == 20
    assert all(c["line_length"] > 512 for c in cases if c["case"].startswith("long"))
    assert not {c["key"] for c in cases}.intersection(
        c["key"] for _, c in instruction.pairs()
    )


def test_frozen_counts():
    trial = bench.review(DATA / "paired.jsonl")
    for arm, correct, reads, calls in zip(
        bench.ARMS, (4, 10, 11), (0, 2, 2), (20, 22, 22), strict=True
    ):
        total = trial[arm]["all"]
        assert (total["trials"], total["correct"]) == (20, correct)
        assert (total["rereads"], total["calls"]) == (reads, calls)
        assert total["wrong_number"] == total["unsupported"] == total["malformed"] == 0
        assert total["wrong_unknown"] + total["correct"] == total["trials"]
        assert trial[arm]["ambiguous"]["correct"] == 4
        assert trial[arm]["long"]["wrong_unknown"] == 4
    assert trial[bench.Strategy.CONTEXT]["all"]["stale_visible"] == 1
    a, b = instruction.review(DATA / "control.jsonl")
    assert (a["trials"], a["correct"], b["trials"], b["correct"]) == (8, 0, 8, 1)


def test_incorrect_stale_guess_and_missing_evidence():
    c = bench.build(1, 1)
    row = json.loads(
        next(
            line
            for line in (DATA / "paired.jsonl").read_text().splitlines()
            if json.loads(line)["case"] == c["case"]
        )
    )
    wrong = bench.score(dict(row, answer=c["old"]), c)
    assert wrong["wrong_number"] == wrong["stale_answer"] == 1
    assert not wrong["correct"]
    guess = bench.score(dict(row, answer=c["expected"], visible=[[]]), c)
    assert guess["unsupported"] and not guess["correct"]
    with pytest.raises(AssertionError):
        bench.score(dict(row, fixture="other"), c)


async def test_first_projection_replays_without_a_model():
    cases = {c["case"]: c for c in bench.plan()}
    reg = bench.registry()
    try:
        for line in (DATA / "paired.jsonl").read_text().splitlines():
            row = json.loads(line)
            dry = await bench.trial(
                reg, cases[row["case"]], bench.Strategy(row["strategy"]), dry=True
            )
            assert dry["visible"][0] == row["visible"][0]
    finally:
        await reg.close()
