"""Read-only development evidence for non-CSV runs. Nothing here edits policies."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

import aiosqlite
from pydantic import BaseModel, ConfigDict

from app.agent.events import AgentEventType
from app.agent.process_events import public_event_value
from app.checkpoint.model_requests import ModelRequestStore

from .mining import Fingerprint, _Checkpoints, _closed, _digest, _Traces
from .strategies import Strategy, version

AXES = (Strategy.TOOL, Strategy.CONTEXT, Strategy.SPLIT)
THRESHOLD = 3


class Evidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    root: Fingerprint
    group: Fingerprint
    signals: tuple[Strategy, ...]
    eligible: bool


async def extract(
    database: Path, run_id: str, *, group: str, injected: bool = False
) -> Evidence | None:
    """Only complete, consistent, non-recovered baseline attempts can vote."""
    if not database.is_file() or not group.strip() or not run_id.strip():
        return None
    try:
        async with aiosqlite.connect(
            database.resolve().as_uri() + "?mode=ro", uri=True
        ) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN")
            traces, checkpoints = _Traces(db), _Checkpoints(db)
            trace = await traces.get(run_id)
            checkpoint = await checkpoints.get(run_id)
            if not trace or not checkpoint or checkpoint.delivery:
                return None
            chain = await checkpoints.chain_run_ids(run_id)
            events = await traces.load_events(run_id)
            if not chain or len(events) < 2:
                return None
            start, end = events[0], events[-1]
            signals = tuple(Strategy(item) for item in end.adaptive_signals)
            bill = await ModelRequestStore(checkpoints._connect).snapshot_for_trace(
                run_id
            )
            ops = await checkpoints.operations(run_id)
            # Public events contain redacted process receipts. Compare the
            # same projection without modifying any persisted checkpoint.
            public_checkpoint = checkpoint.model_copy(
                update={
                    "completed_tool_results": tuple(
                        public_event_value(r) for r in checkpoint.completed_tool_results
                    )
                }
            )
            eligible = bool(
                not injected
                and chain == (run_id,)
                and not checkpoint.recovered_by_run_id
                and start.type == AgentEventType.AGENT_STARTED
                and start.adaptive_strategy == Strategy.BASELINE
                and start.adaptive_version == version(Strategy.BASELINE)
                and start.harness_policy == "baseline"
                and end.adaptive_eligible
                and end.adaptive_hits == 0
                and _closed(public_checkpoint, trace, events, start, end)
                and end.result
                and end.result.learnable
                and all(e.approval_decision != "denied" for e in events)
                and all(r.success for r in checkpoint.completed_tool_results)
                and all(op.state == "confirmed" for op in ops)
                and bill
                and not bill.unknown
                and all(s in AXES for s in signals)
            )
            return Evidence(
                root=_digest("root:" + chain[0]),
                group=_digest("group:" + group.strip().casefold()),
                eligible=eligible,
                signals=signals,
            )
    except (aiosqlite.Error, KeyError, ValueError, OSError, TypeError, IndexError):
        return None


def proposals(samples: Sequence[Evidence]) -> dict:
    """Reject conflicting labels for a recovery root. Count a group at most once."""
    roots: dict[str, set[Evidence]] = defaultdict(set)
    for row in samples:
        roots[row.root].add(row)
    unique = [next(iter(rows)) for rows in roots.values() if len(rows) == 1]
    counts = {
        axis.value: len(
            {row.group for row in unique if row.eligible and axis in row.signals}
        )
        for axis in AXES
    }
    return {
        "threshold": THRESHOLD,
        "groups": counts,
        "candidates": [name for name, count in counts.items() if count >= THRESHOLD],
        "roots": len(roots),
        "conflicts": len(roots) - len(unique),
        "excluded": len(roots) - sum(row.eligible for row in unique),
    }
