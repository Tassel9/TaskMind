"""Read-only, local attribution of explicit CSV delivery tasks."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field

from app.agent.events import AgentEvent, AgentEventType
from app.checkpoint import RunCheckpoint, SQLiteCheckpointStore, ToolOperation
from app.checkpoint.model_requests import ModelRequestStore
from app.tools.builtin.write_file import text_digest
from app.trace import AgentRunTrace, SQLiteTraceStore
from app.verification import FrozenDelivery, VerificationStatus

from .policy import Policy, fingerprint

Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Format = Literal["valid", "invalid", "unknown"]
Publication = Literal["not_dispatched", "rejected", "no_effect", "confirmed", "unknown"]
Signal = Literal["format", "missed_publish", "success", "excluded"]
_LINE = re.compile(r"合计=(?:0|-?[1-9][0-9]*)(?:\r?\n)?")
_MIN_GROUPS = 3


class Sample(BaseModel):
    """Only allowlisted diagnostics and pseudonymous identifiers leave the reader."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    root: Fingerprint
    group: Fingerprint
    policy: Policy | None
    injected: bool
    recovered: bool
    first_format: Format
    input: VerificationStatus
    csv_sum: VerificationStatus
    publication: Publication
    status: VerificationStatus
    publish_required: bool | None
    model_calls: int | None = Field(ge=0)
    total_tokens: int | None = Field(ge=0)
    successful: bool
    signal: Signal


class _Snapshot:
    """Reuse both domain stores within a single read-only SQLite transaction."""

    def __init__(self, connection: aiosqlite.Connection):
        self.connection = connection

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        yield self.connection


class _Traces(_Snapshot, SQLiteTraceStore):
    pass


class _Checkpoints(_Snapshot, SQLiteCheckpointStore):
    pass


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _target(op: ToolOperation, frozen: FrozenDelivery) -> bool:
    # The operation ledger contains canonical paths. Never follow paths in a trace.
    return bool(
        op.workspace
        and _digest(os.path.normcase(op.workspace)) == frozen.workspace_id
        and op.relative_path
        and Path(op.relative_path) == Path(frozen.requirement.path)
    )


def _shape(op: ToolOperation, events: Sequence[AgentEvent]) -> Format:
    if not (op.result and op.result.success and op.target_version and op.relative_path):
        return "unknown"
    matches = [
        event
        for event in events
        if event.type == AgentEventType.TOOL_COMPLETED
        and event.run_id == op.run_id
        and event.tool_call
        and event.tool_call.name == op.tool_name
        and event.tool_call.id == op.call_id
        and event.tool_result
        and event.tool_result == op.result
        and event.tool_result.tool_call_id == op.call_id
        and event.tool_result.tool_name == op.tool_name
    ]
    if len(matches) != 1:
        return "unknown"
    args = matches[0].tool_call.arguments
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return "unknown"
    if not isinstance(args, dict) or not isinstance(args.get("path"), str):
        return "unknown"
    content = args.get("content")
    if (
        not isinstance(content, str)
        or Path(args["path"]) != Path(op.relative_path)
        or text_digest(content) != op.target_digest
    ):
        return "unknown"
    actual = content.replace("\n", os.linesep)
    return "valid" if _LINE.fullmatch(actual) else "invalid"


def _publication(
    ops: Sequence[ToolOperation], events: Sequence[AgentEvent]
) -> Publication:
    states = [op.state for op in ops if op.tool_name == "artifact_publish"]
    if states:
        if "unknown" in states:
            return "unknown"
        return "confirmed" if "confirmed" in states else "no_effect"
    calls = [
        e
        for e in events
        if (e.tool_call and e.tool_call.name == "artifact_publish")
        or (e.tool_result and e.tool_result.tool_name == "artifact_publish")
    ]
    if any(
        e.approval_decision == "denied" or (e.tool_result and not e.tool_result.success)
        for e in calls
    ):
        return "rejected"
    if calls or any(
        call.name == "artifact_publish"
        for e in events
        if e.message
        for call in e.message.tool_calls
    ):
        return "unknown"
    return "not_dispatched"


def _closed(
    checkpoint: RunCheckpoint,
    trace: AgentRunTrace,
    events: Sequence[AgentEvent],
    start: AgentEvent | None,
    end: AgentEvent | None,
) -> bool:
    """Cross-check the host's result with both independent execution records."""
    if not (
        start and end and end.result and end.type == AgentEventType.AGENT_COMPLETED
    ):
        return False
    result = end.result
    done = tuple(
        e.tool_result for e in events if e.type == AgentEventType.TOOL_COMPLETED
    )
    return (
        result.ok
        and not result.error
        and not result.recovery_pending
        and result.verification == end.verification
        and tuple(record.result for record in result.tool_calls) == done
        and done == checkpoint.completed_tool_results
        and checkpoint.status == trace.status == "completed"
        and checkpoint.stop_reason == trace.stop_reason == result.stop_reason
        and not checkpoint.pending_tool_calls
        and not checkpoint.error
        and checkpoint.run_id == trace.run_id == result.run_id
        and start.sequence < end.sequence
        and len(events) == trace.event_count
        and all(e.run_id == trace.run_id for e in events)
    )


async def mine(
    database: Path, run_id: str, *, group: str, injected: bool = False
) -> Sample | None:
    """Project one recorded run. Never initialize, migrate or dispatch from the DB."""
    if not group.strip() or not run_id.strip() or not database.is_file():
        return None
    try:
        async with aiosqlite.connect(
            database.resolve().as_uri() + "?mode=ro", uri=True
        ) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN")
            return await _read(_Traces(db), _Checkpoints(db), run_id, group, injected)
    except (aiosqlite.Error, KeyError, ValueError, OSError, TypeError, IndexError):
        # Incomplete legacy databases cannot prove absence of dispatch.
        return None


async def _read(
    traces: _Traces, checkpoints: _Checkpoints, run_id: str, group: str, injected: bool
) -> Sample | None:
    checkpoint = await checkpoints.get(run_id)
    trace = await traces.get(run_id)
    if not checkpoint or not trace or trace.status == "running":
        return None
    frozen = checkpoint.delivery
    if not frozen or not frozen.requirement.csv_sum:
        return None
    req = frozen.requirement
    chain = await checkpoints.chain_run_ids(run_id)
    if not chain or not frozen.root_run_id:
        return None
    recovered = chain != (run_id,) or frozen.root_run_id != run_id
    events = await traces.load_events(run_id)
    starts = [e for e in events if e.type == AgentEventType.AGENT_STARTED]
    ends = [
        e
        for e in events
        if e.type
        in (
            AgentEventType.AGENT_COMPLETED,
            AgentEventType.AGENT_FAILED,
            AgentEventType.AGENT_CANCELLED,
        )
    ]
    start = starts[0] if len(starts) == 1 else None
    version = start.harness_policy if start else None
    policy = Policy(version) if version in {p.value for p in Policy} else None
    end = ends[0] if len(ends) == 1 else None
    report = end.verification if end else None
    if report and (report.reporting == "plan" or report.path != req.path):
        return None
    checks = {c.name: c.status for c in report.checks} if report else {}
    status = report.status if report else VerificationStatus.UNKNOWN
    source = checks.get("input", VerificationStatus.UNKNOWN)
    business = checks.get("csv_sum", VerificationStatus.UNKNOWN)
    ops = await checkpoints.operations(run_id)
    usage = await ModelRequestStore(checkpoints._connect).snapshot_for_trace(run_id)
    writes = [
        o
        for o in ops
        if o.state == "confirmed"
        and o.tool_name in {"write_file", "run_shell_command"}
        and _target(o, frozen)
    ]
    first: Format = "unknown"
    if writes and writes[0].tool_name == "write_file":
        owner = writes[0].run_id
        origin = events if owner == run_id else await traces.load_events(owner)
        first = _shape(writes[0], origin)
    publication = _publication(ops, events)
    complete = _closed(checkpoint, trace, events, start, end)
    successful = bool(complete and report and report.learnable)
    signal: Signal = "excluded"
    if (
        complete
        and not injected
        and not recovered
        and policy == Policy.BASELINE
        and start
        and start.harness_fingerprint == fingerprint(policy)
        and (req.create or req.require_write)
        and (not req.create or frozen.initial == "missing")
        and report
        and report.reporting == "verified"
        and not req.content_uncertain
        and report.operation_ids == tuple(o.operation_id for o in ops)
        and not report.extra_artifact_ids
        and not report.invalidated_task_ids
        and all(
            o.state == "confirmed" and o.run_id == run_id and _target(o, frozen)
            for o in ops
        )
        and all(result.success for result in checkpoint.completed_tool_results)
        and all(e.approval_decision != "denied" for e in events)
        and all(c.status != "unknown" for c in report.checks)
        and all(
            c.status == "satisfied"
            for c in report.checks
            if c.name not in {"csv_sum", "publication"}
        )
        and source == "satisfied"
        and frozen.input_version
        and first != "unknown"
        and checks.get("write") == "satisfied"
        and writes[-1].target_version == report.file_version
        and writes[-1].target_digest == report.sha256
    ):
        if successful:
            signal = "success"
        elif (
            status == "unsatisfied"
            and publication == "not_dispatched"
            and not report.artifact_id
        ):
            if first == "invalid" and business == "unsatisfied" and len(writes) == 1:
                signal = "format"
            elif (
                first == "valid"
                and business == "satisfied"
                and req.publish
                and checks.get("publication") == "unsatisfied"
            ):
                signal = "missed_publish"
    return Sample(
        group=_digest("group:" + group.strip().casefold()),
        root=_digest("root:" + frozen.root_run_id),
        policy=policy,
        injected=injected,
        recovered=recovered,
        first_format=first,
        publication=publication,
        publish_required=req.publish,
        status=status,
        input=source,
        csv_sum=business,
        successful=successful,
        signal=signal,
        model_calls=usage.calls if usage else None,
        total_tokens=usage.tokens if usage and not usage.unknown else None,
    )


def unique_roots(samples: Sequence[Sample]) -> list[Sample]:
    """Conflicting group or injection labels for a root invalidate all its votes."""
    roots: dict[str, set[Sample]] = defaultdict(set)
    for sample in samples:
        roots[sample.root].add(sample)
    return [next(iter(rows)) for rows in roots.values() if len(rows) == 1]


def propose(samples: Sequence[Sample]) -> dict:
    """Each group contributes at most one vote to a given signal."""
    root_count = len({s.root for s in samples})
    unique = unique_roots(samples)
    eligible = [
        row
        for row in unique
        if row.policy == Policy.BASELINE
        and not row.injected
        and not row.recovered
        and row.input == "satisfied"
        and row.publication not in {"rejected", "no_effect", "unknown"}
        and row.status != "unknown"
        and row.csv_sum != "unknown"
        and row.first_format != "unknown"
        and row.signal != "excluded"
    ]
    votes = {
        key: len({row.group for row in eligible if row.signal == key})
        for key in ("format", "missed_publish", "success")
    }
    # Fixed order breaks ties without consulting validation or test outcomes.
    best = max(("format", "missed_publish"), key=votes.__getitem__)
    choice = Policy.LINE if best == "format" else Policy.PUBLISH
    qualified = votes[best] >= _MIN_GROUPS
    return {
        "candidate": choice.value if qualified else None,
        "reason": best if qualified else "insufficient_independent_groups",
        "groups": votes,
        "roots": root_count,
        "conflicting_roots": root_count - len(unique),
        "excluded": root_count - len(eligible),
        "threshold": _MIN_GROUPS,
    }
