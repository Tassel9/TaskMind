"""Bounded, deterministic checks over host-owned input and output snapshots."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path

from app.artifact import FileSnapshot, snapshot_file
from app.sandbox.windows import checked_file

from .models import CsvSum, FrozenDelivery, VerificationCheck, VerificationStatus

MAX_INPUT = 8 * 1024 * 1024
MAX_REPORT = 256
_INTEGER = re.compile(r"[+-]?[0-9]{1,128}")


def read_source(root: Path | None, rule: CsvSum) -> FileSnapshot | None:
    if root is None:
        return None
    try:
        path = checked_file(root, rule.path)
        if path.stat().st_size > MAX_INPUT or path.resolve(strict=True) != path:
            return None
        source = snapshot_file(root, rule.path, max_content_bytes=MAX_INPUT)
        if Path(source.path) == Path(rule.path) and source.content is not None:
            return source
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _total(data: bytes, column: str) -> int | None:
    try:
        rows = csv.reader(
            io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True
        )
        header = next(rows, [])
        if header.count(column) != 1:
            return None
        index = header.index(column)
        total = 0
        count = 0
        for row in rows:
            if len(row) != len(header) or not _INTEGER.fullmatch(row[index]):
                return None
            total += int(row[index])
            count += 1
        return total if count else None
    except (csv.Error, ValueError):
        return None


def check_sum(
    root: Path | None, frozen: FrozenDelivery, report: FileSnapshot | None
) -> tuple[VerificationCheck, VerificationCheck]:
    """Recompute only from bytes matching the original authorized version."""
    rule = frozen.requirement.csv_sum
    assert rule is not None
    source = read_source(root, rule)
    known = source is not None and source.version == frozen.input_version
    input_check = VerificationCheck(
        name="input",
        status=VerificationStatus.SATISFIED if known else VerificationStatus.UNKNOWN,
        detail=(
            f"输入 {rule.path} 与确认时的版本一致"
            if known
            else f"输入 {rule.path} 已变化或无法确认原版本"
        ),
    )
    expected = (
        _total(source.content, rule.column)
        if known and source and source.content is not None
        else None
    )
    status = VerificationStatus.UNKNOWN
    if not known:
        detail = "无法依据原输入核对合计"
    elif expected is None:
        detail = "CSV 列缺失、重复、为空或含无效整数，需确认数据"
    elif report is None:
        detail = "没有可核对合计的成品"
    else:
        answer = f"合计={expected}".encode()
        matched = report.content in (answer, answer + b"\n", answer + b"\r\n")
        status = (
            VerificationStatus.SATISFIED if matched else VerificationStatus.UNSATISFIED
        )
        detail = (
            f"报告与 {rule.column} 列整数合计一致"
            if matched
            else f"报告数值或格式与 {rule.column} 列整数合计不符"
        )
    return input_check, VerificationCheck(name="csv_sum", status=status, detail=detail)
