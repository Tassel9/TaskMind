"""Validate the diagnostic batch independently of any model or policy."""

import csv
import hashlib
import io
import re

import pytest

from tests.eval.adaptive_cases import CASES, Case
from tests.eval.first_write_cases import NEW_CASES

FROZEN = "61f9257dbfa4d7d5341f6845d847b51249ab0c465ab30acf46dc5743d9904e1e"
TOTALS = (52, -45, 37, -42, 64, -59, 58, -68)


def test_new_diagnostic_manifest():
    assert isinstance(NEW_CASES, tuple)
    assert [c.case_id for c in NEW_CASES] == [f"followup-{n:02}" for n in range(1, 9)]
    assert all(c.split == "dev" and c.publish is True for c in NEW_CASES)
    digest = hashlib.sha256("".join(c.spec_hash for c in NEW_CASES).encode())
    assert digest.hexdigest() == FROZEN
    assert tuple(sum(c.amounts) for c in NEW_CASES) == TOTALS


def _template(case: Case) -> str:
    text = case.prompt.replace(case.source, "CSV").replace(case.path, "OUT")
    text = text.replace(case.column, "COL")
    return re.sub(r"[\W_]+", "", text)


def test_disjoint_from_scored_and_earlier_development_cases():
    combined = CASES + NEW_CASES
    for field in ("case_id", "source", "path", "column", "csv_text", "spec_hash"):
        assert len({getattr(c, field) for c in combined}) == len(combined)
    assert len({_template(c) for c in combined}) == len(combined)
    assert len({tuple(sorted(c.amounts)) for c in combined}) == len(combined)
    prior_numbers = {x for c in CASES for x in c.amounts}
    new_numbers = {x for c in NEW_CASES for x in c.amounts}
    assert prior_numbers & new_numbers == {0}
    assert len(set(TOTALS)) == len(NEW_CASES)
    assert set(TOTALS).isdisjoint(sum(c.amounts) for c in CASES)


@pytest.mark.parametrize("case", NEW_CASES, ids=lambda case: case.case_id)
def test_reports_and_independent_csv_values(case: Case):
    assert re.fullmatch(r"[a-z]+\.csv", case.source)
    assert re.fullmatch(r"[a-z]+\.md", case.path)
    assert all(
        word in case.prompt
        for word in (
            case.source,
            case.column,
            case.path,
            "新建",
            "发布",
            "合计=整数",
        )
    )
    assert re.search("简报|日报", case.prompt)
    assert not re.search(r"\d", case.prompt)
    reader = csv.DictReader(io.StringIO(case.csv_text, newline=""), strict=True)
    assert reader.fieldnames and reader.fieldnames.count(case.column) == 1
    rows = list(reader)
    assert all(None not in row and all(row.values()) for row in rows)
    assert all(re.fullmatch(r"-?\d+", row[case.column]) for row in rows)
    values = tuple(int(row[case.column]) for row in rows)
    assert values == case.amounts
    assert min(values) < 0 < max(values) and 0 in values
