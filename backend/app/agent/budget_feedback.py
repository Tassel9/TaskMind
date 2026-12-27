"""Run-local observations for optional tool-result budgeting."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from dataclasses import dataclass, field

from app.context.elastic import BudgetSignal
from app.models.types import ModelUsage

from .result import ToolCallRecord


def _reliable_usage(usage: ModelUsage) -> bool:
    """A successful tool call needs one complete, consistent usage receipt."""

    hit, miss = usage.cached_input_tokens, usage.uncached_input_tokens
    return (
        usage.model_calls == 1
        and usage.input_tokens > 0
        and usage.output_tokens > 0
        and usage.total_tokens == usage.input_tokens + usage.output_tokens
        and hit is not None
        and miss is not None
        and hit >= 0
        and miss >= 0
        and usage.input_tokens == hit + miss
        and usage.cache_read_input_tokens in (None, hit)
        and (
            usage.cache_write_input_tokens is None
            or 0 <= usage.cache_write_input_tokens <= miss
        )
    )


@dataclass(slots=True)
class BudgetFeedback:
    """Track a continuous sequence of distinct, archived, successful file reads.

    Never persist source text. One non-read, incomplete record or repeated path
    ends eligibility for this Run. A prefix rebuild or model switch resets
    the forecast.
    """

    paths: set[str] = field(default_factory=set)
    valid: bool = True
    previous: tuple[str, str, int] | None = None
    previous_response: tuple[str, str] | None = None
    estimate: int = 0
    actual: int = 0
    ratio: float = 1.0
    growth: tuple[int, ...] = ()

    def observe(
        self,
        *,
        records: tuple[ToolCallRecord, ...],
        usage: ModelUsage,
        estimate: int,
        identity: tuple[str, str, int],
        prefix_preserved: bool,
        delta: int,
        response_identity: tuple[str, str] | None = None,
    ) -> None:
        if not self.valid:
            return
        if (
            estimate <= 0
            or not _reliable_usage(usage)
            or len(records) != 1
            or not self._new_read(records[0])
        ):
            # A later good receipt cannot repair the cumulative Run budget.
            self.valid = False
            return
        # Learn from just the part added since the preceding settled input.
        # Compare consecutive response identities, not an alias to its snapshot.
        if (
            prefix_preserved
            and identity == self.previous
            and response_identity == self.previous_response
            and self.actual
            and delta > 0
            and usage.input_tokens > self.actual
        ):
            observed = (usage.input_tokens - self.actual) / delta
            change = max(-0.15, min(0.15, 0.2 * (observed - self.ratio)))
            self.ratio = max(0.5, min(2.0, self.ratio + change))
            self.growth = (*self.growth[-1:], delta)
        else:
            self.growth = ()
            self.ratio = 1.0
        self.previous = identity
        self.previous_response = response_identity
        self.estimate = estimate
        self.actual = usage.input_tokens

    def signal(
        self, identity: tuple[str, str, int], headroom: int
    ) -> BudgetSignal | None:
        if not self.valid or identity != self.previous or not self.actual:
            return None
        return BudgetSignal(
            headroom=headroom,
            prev_estimate=self.estimate,
            prev_input=self.actual,
            ratio=self.ratio,
            growth=self.growth,
        )

    def _new_read(self, record: ToolCallRecord) -> bool:
        call, result = record.tool_call, record.result
        if (
            call.name != "read_file"
            or result.tool_name != call.name
            or result.tool_call_id != call.id
            or not result.success
            or result.output_truncated
            or result.error
            or result.evidence_error
            or not result.output
            or len(result.output) != result.output_chars
            or not re.fullmatch("[a-f0-9]{32}", result.evidence_id or "")
            or result.output_sha256
            != hashlib.sha256(result.output.encode()).hexdigest()
        ):
            return False
        args = call.arguments
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (ValueError, RecursionError):
                return False
        if not isinstance(args, dict) or set(args) != {"path"}:
            return False
        path = args["path"]
        if not isinstance(path, str) or not path:
            return False
        key = posixpath.normpath(path.replace("\\", "/")).casefold()
        if key.startswith(("/", "../")) or key in (".", "..") or key in self.paths:
            return False
        self.paths.add(key)
        return True
