"""Supplement the frozen end-state miner with verified first-write evidence."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import aiosqlite

from app.agent.events import AgentEventType

from .mining import (
    Sample,
    _Checkpoints,
    _closed,
    _read,
    _target,
    _Traces,
    propose,
    unique_roots,
)
from .policy import Policy, fingerprint


class Observation(Sample):
    # A failed publication never becomes a positive example for publication.
    first_write_issue: bool = False

    def export(self) -> dict:
        data = self.model_dump(mode="json")
        data["chargeable_tokens"] = data.pop("total_tokens")
        return data


async def _first_write(
    traces: _Traces, checkpoints: _Checkpoints, rid: str, sample: Sample
) -> bool:
    if not (
        sample.policy == Policy.BASELINE
        and not sample.injected
        and not sample.recovered
        and sample.first_format == "invalid"
        and sample.input == "satisfied"
        and sample.csv_sum != "unknown"
        and sample.status == "unsatisfied"
        and sample.publish_required
        and sample.publication == "no_effect"
    ):
        return False
    # Use the very same read transaction as the frozen projection. Missing
    # cross-store evidence disqualifies a vote, even if the run looks plausible.
    checkpoint = await checkpoints.get(rid)
    trace = await traces.get(rid)
    events = await traces.load_events(rid)
    if not checkpoint or not trace or not events or not checkpoint.delivery:
        return False
    frozen = checkpoint.delivery
    req = frozen.requirement
    start, end = events[0], events[-1]
    report = end.verification
    if not (
        start.type == AgentEventType.AGENT_STARTED
        and start.harness_fingerprint == fingerprint(Policy.BASELINE)
        and _closed(checkpoint, trace, events, start, end)
        and report
        and report.reporting == "verified"
        and not report.artifact_id
        and not report.extra_artifact_ids
        and not report.invalidated_task_ids
        and (req.create or req.require_write)
        and not req.content_uncertain
        and (not req.create or frozen.initial == "missing")
        and frozen.input_version
        and all(e.approval_decision != "denied" for e in events)
    ):
        return False
    checks = {c.name: c.status for c in report.checks}
    if (
        checks.get("write") != "satisfied"
        or checks.get("publication") != "unsatisfied"
        or any(
            v != "satisfied"
            for k, v in checks.items()
            if k not in {"csv_sum", "publication"}
        )
    ):
        return False
    ops = await checkpoints.operations(rid)
    if [op.tool_name for op in ops] not in (
        ["write_file", "artifact_publish"],
        ["write_file", "artifact_publish", "write_file"],
    ):
        return False
    first, attempt = ops[:2]
    final = ops[-1] if len(ops) == 3 else first
    if not (
        report.operation_ids == tuple(op.operation_id for op in ops)
        and all(op.run_id == rid and _target(op, frozen) for op in ops)
        and first.state == final.state == "confirmed"
        and first.target_version
        and first.target_version == attempt.target_version
        and first.target_digest == attempt.target_digest
        and attempt.state == "no_effect"
        and attempt.result
        and not attempt.result.success
        and (attempt.result.error or "").startswith("Tool not applied: ")
        and final.target_version == report.file_version
        and final.target_digest == report.sha256
    ):
        return False
    results = checkpoint.completed_tool_results
    if any(not r.success and r != attempt.result for r in results):
        return False
    effects = [r for r in results if r.tool_name not in {"read_file", "list_files"}]
    if effects != [op.result for op in ops]:
        return False
    cursor = await traces.connection.execute(
        "SELECT 1 FROM artifacts WHERE run_id = ? OR operation_id = ? LIMIT 1",
        (rid, attempt.operation_id),
    )
    return (await cursor.fetchone()) is None


async def observe(
    database: Path, run_id: str, *, group: str, injected: bool = False
) -> Observation | None:
    if not group.strip() or not run_id.strip() or not database.is_file():
        return None
    try:
        async with aiosqlite.connect(
            database.resolve().as_uri() + "?mode=ro", uri=True
        ) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN")
            traces, checkpoints = _Traces(db), _Checkpoints(db)
            sample = await _read(traces, checkpoints, run_id, group, injected)
            if sample is None:
                return None
            issue = await _first_write(traces, checkpoints, run_id, sample)
            return Observation(**sample.model_dump(), first_write_issue=issue)
    except (aiosqlite.Error, KeyError, ValueError, OSError, TypeError, IndexError):
        return None


def recommend(samples: Sequence[Observation]) -> dict:
    result = propose(samples)
    unique = unique_roots(samples)
    groups = {
        s.group
        for s in unique
        if s.signal == "format"
        and s.policy == Policy.BASELINE
        and not s.injected
        and not s.recovered
        and s.publication == "not_dispatched"
        and s.first_format == "invalid"
        and s.input == "satisfied"
        and s.csv_sum == s.status == "unsatisfied"
    }
    additional = {
        s.group
        for s in unique
        if isinstance(s, Observation)
        and s.first_write_issue
        and s.signal == "excluded"
        and s.policy == Policy.BASELINE
        and not s.injected
        and not s.recovered
        and s.publication == "no_effect"
        and s.first_format == "invalid"
        and s.input == "satisfied"
        and s.status == "unsatisfied"
        and s.csv_sum != "unknown"
        and s.publish_required
    }
    count = len(groups | additional)
    result["first_write"] = {
        "additional_groups": len(additional - groups),
        "total_format_groups": count,
    }
    if (
        count >= max(result["threshold"], result["groups"]["missed_publish"])
        and additional
    ):
        result.update(candidate=Policy.LINE.value, reason="first_write_format")
    return result
