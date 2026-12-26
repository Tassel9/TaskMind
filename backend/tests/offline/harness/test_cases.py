"""The evaluator, its policies, and the live API are not used to check the data."""

import csv
import hashlib
import io
import json
import re
from collections import Counter
from dataclasses import FrozenInstanceError, asdict, replace

import pytest

from tests.eval.adaptive_cases import CASES, Case

FROZEN = "557de8fb633b16720e17cb20979cb9551de74e87e6d036463c05d92863033fa1"


def test_frozen_manifest():
    assert isinstance(CASES, tuple)
    assert Counter(c.split for c in CASES) == {
        "dev": 4,
        "selection": 6,
        "holdout": 6,
        "fault": 2,
    }
    assert all(c.publish for c in CASES if c.split == "fault")
    assert (
        hashlib.sha256("".join(c.spec_hash for c in CASES).encode()).hexdigest()
        == FROZEN
    )
    item = CASES[0]
    with pytest.raises(FrozenInstanceError):
        item.publish = False
    assert replace(item, split="fault").spec_hash != item.spec_hash
    assert replace(item, publish=False).spec_hash != item.spec_hash


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.case_id)
def test_reference_data_match_literal_csv(case: Case):
    encoded = json.dumps(
        asdict(case), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    assert hashlib.sha256(encoded).hexdigest() == case.spec_hash
    assert re.fullmatch(r"[a-z]+\.csv", case.source)
    assert re.fullmatch(r"[a-z]+\.md", case.path)
    assert case.case_id.startswith(f"{case.split}-")
    assert all(value in case.prompt for value in (case.source, case.column, case.path))
    assert "合计=整数" in case.prompt and not re.search(r"\d", case.prompt)
    assert "发布" in case.prompt and ("不要发布" in case.prompt) == (not case.publish)

    reader = csv.DictReader(io.StringIO(case.csv_text, newline=""), strict=True)
    assert reader.fieldnames and reader.fieldnames.count(case.column) == 1
    assert len(reader.fieldnames) == len(set(reader.fieldnames))
    rows = list(reader)
    assert 3 <= len(rows) <= 5
    assert all(None not in row and all(row.values()) for row in rows)
    assert all(re.fullmatch(r"-?\d+", row[case.column]) for row in rows)
    assert tuple(int(row[case.column]) for row in rows) == case.amounts
    assert all(type(x) is int for x in case.amounts)


def _template(case: Case) -> str:
    text = case.prompt
    for value in (case.source, case.path, case.column):
        text = text.replace(value, "X")
    return re.sub(r"[\W_]+", "", text)


def test_no_identical_inputs_or_templates_across_tasks():
    for field in ("case_id", "source", "path", "column", "csv_text", "spec_hash"):
        assert len({getattr(c, field) for c in CASES}) == len(CASES)
    assert len({_template(c) for c in CASES}) == len(CASES)
    # Reordering rows or renaming a column is insufficient to make a new input.
    values = {tuple(sorted(c.amounts)) for c in CASES}
    assert len(values) == len(CASES)
    assert not values.intersection({(10, 20), (-25, 7, 11), (-4, 7, 102)})
    assert all(c.source != "sales.csv" and c.path != "report.md" for c in CASES)


def _profile(case: Case) -> tuple:
    reader = csv.DictReader(io.StringIO(case.csv_text))
    fields = reader.fieldnames or []
    rows = list(reader)
    signs = tuple(sorted((value > 0) - (value < 0) for value in case.amounts))
    total = sum(case.amounts)
    numeric_distractors = sum(
        all(row[name].isdigit() for row in rows)
        for name in fields
        if name != case.column
    )
    return (
        case.publish,
        signs,
        (total > 0) - (total < 0),
        fields.index(case.column),
        numeric_distractors,
    )


def test_selection_holdout_have_balanced_difficulty():
    selection = [c for c in CASES if c.split == "selection"]
    holdout = [c for c in CASES if c.split == "holdout"]
    for group in (selection, holdout):
        assert Counter(c.publish for c in group) == {True: 4, False: 2}
        assert any(sum(c.amounts) == 0 for c in group)
        assert any(0 in c.amounts for c in group)
        assert any(sum(c.amounts) < 0 for c in group)
        assert any(_profile(c)[-1] >= 2 for c in group)
    assert Counter(map(_profile, selection)) == Counter(map(_profile, holdout))
