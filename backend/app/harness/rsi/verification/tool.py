"""Run-local verification of single-parameter proposals against cited failures."""

import json
import re
from collections.abc import Awaitable, Callable, Sequence

from pydantic import Field

from app.harness.preview_v2 import _unique_fields
from app.harness.rsi.optimizer import Change, Observation, StrictRecord, parse
from app.harness.rsi.projection import Retention
from app.models.types import ToolDefinition
from app.tools.base import BaseTool


class ReplayResult(StrictRecord):
    group: str
    parent: str
    root: str
    policy: Retention
    visible: bool
    direct: bool
    correct: bool
    blocked: bool


Replay = Callable[[Observation, Retention], Awaitable[ReplayResult]]


class Decision(StrictRecord):
    keep: tuple[int, ...] = Field(max_length=2)


_JSON_BLOCK = re.compile(r"\x60{3}json\r?\n([^\x60]+)\r?\n\x60{3}")


def terminal_json(answer: str) -> str:
    """One bounded JSON document, optionally wrapped in one literal JSON fence."""
    if not isinstance(answer, str) or len(answer) > 500:
        raise ValueError("Invalid decision")
    block = _JSON_BLOCK.fullmatch(answer.strip())
    raw = block[1] if block else answer
    json.loads(raw, object_pairs_hook=_unique_fields)
    return raw


def selected_policies(answer: str, attempts: Sequence[dict]) -> list[dict]:
    """Resolve indices only against the trusted execution log."""
    keep = Decision.model_validate_json(terminal_json(answer)).keep
    if len(set(keep)) != len(keep) or any(not 1 <= i <= len(attempts) for i in keep):
        raise ValueError("Unknown or duplicate attempt")
    return [
        attempts[i - 1]["policy"]
        for i in keep
        if attempts[i - 1]["status"] in ("pass", "partial")
    ]


class VerifyCandidate(BaseTool):
    """The executor supplies a trusted replay function. The model supplies only data."""

    def __init__(
        self,
        rows: Sequence[Observation],
        *,
        parent_id: str,
        target: Retention,
        replay: Replay,
        feedback: bool = True,
        forbidden: Sequence[Retention] = (),
    ):
        self.rows = {row.group: row for row in rows}
        if (
            not rows
            or len(rows) != len(self.rows)
            or len({r.root for r in rows}) != len(rows)
            or any(r.parent != parent_id or r.split != "dev" for r in rows)
        ):
            raise ValueError("Invalid development group")
        self.target = target
        self.replay = replay
        self.feedback = feedback
        self.seen: set[str] = set()
        self.attempts: list[dict] = []
        self.forbidden = set(forbidden)
        self.internal_error = False
        self.allowed_on_turn = False

    @property
    def definition(self):
        return ToolDefinition(
            name="verify_candidate",
            description=(
                "提交一项修改，验证已见反例。每个候选均从同一个父版出发。"
                "仅能引用曾经出现在请求里的 OBS，最多 8 条。"
                "reason 是成因，prediction 是期望变化，risk 是可能退步。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "parameter": {
                        "type": "string",
                        "enum": ["max_matches", "context_lines"],
                    },
                    "value": {"type": "integer"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                    "prediction": {"type": "string"},
                    "risk": {"type": "string"},
                },
                "required": list(Change.model_fields),
                "additionalProperties": False,
            },
            strict=True,
            record_output=False,
        )

    async def _check(self, args):
        try:
            raw = json.dumps({"changes": [args]}, ensure_ascii=False, allow_nan=False)
            change = parse(raw, self.target, self.seen).changes[0]
            new = change.apply(self.target)
        except (ValueError, TypeError, RecursionError):
            return None, "invalid_or_unseen", []
        if new in self.forbidden:
            return None, "repeat_or_rejected", []
        self.forbidden.add(new)
        checked = []
        for group in change.evidence:
            row = self.rows[group]
            if row.visible or not row.rereads:
                checked.append([group, "not_a_missing_record"])
                continue
            r = ReplayResult.model_validate(await self.replay(row, new))
            if (r.group, r.parent, r.root, r.policy) != (
                group,
                row.parent,
                row.root,
                new,
            ) or (r.direct and not (r.correct and r.visible)):
                raise ValueError("Replay result not bound to the cited failure")
            if r.blocked or not r.correct:
                state = "regression"
            elif not r.visible:
                state = "still_missing"
            elif not r.direct:
                state = "still_rereads"
            else:
                state = "restored"
            checked.append([group, state])
        states = [k for _, k in checked]
        if "regression" in states or "restored" not in states:
            status = "failed"
        else:
            status = "pass" if set(states) == {"restored"} else "partial"
        return new.model_dump(), status, checked

    async def execute(self, arguments):
        if not self.allowed_on_turn or len(self.attempts) >= 2:
            raise ValueError("One candidate per turn and at most two per run")
        self.allowed_on_turn = False
        try:
            policy, status, cases = await self._check(arguments)
        except Exception:
            self.internal_error = True
            raise
        seq = len(self.attempts) + 1
        event = dict(
            attempt=seq,
            arguments=arguments,
            seen=sorted(self.seen),
            policy=policy,
            status=status,
            checks=cases,
        )
        self.attempts.append(event)
        payload = {"attempt": seq}
        if self.feedback:
            payload.update(status=status, checks=cases)
        else:
            payload.update(status="recorded")
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def select(self, answer: str):
        """No unchecked action can be introduced in the terminal response."""
        if self.internal_error:
            raise ValueError("Incomplete host replay")
        return selected_policies(answer, self.attempts)
