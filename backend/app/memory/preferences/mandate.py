"""D3: bind use and learning to the current request, before reading a value."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.decision import Decision

from . import signals

# A reference to a habit is not a declaration. The evidence extractor must
# still find and ground a value, even if a persistence cue is present.
_PERSIST = re.compile(
    r"以后|往后|今后|今起|下次|从现在|记住|记一下|存为|长期|每次|"
    r"(?:我|本人)(?:平时|通常|一向|总是|向来|一般|一直|更)?"
    r"(?:喜欢|偏爱|倾向于|习惯(?:于|用|选择|选)|偏好(?:是|为))|"
    r"以后都|(?:改成|设为|作为)(?:我的)?默认|"
    r"\b(?:remember|i prefer|i usually|from now on)\b",
    re.I,
)
_REFERENCE = re.compile(
    r"(?:按|结合|参考|基于|依照|根据|照着?|沿用|考虑|看看|用)"
    r"[^，。！？\n]{0,12}(?:偏好|习惯|喜好|惯例|平时|默认|历史)|"
    r"(?:我|用户)(?:自己)?的(?:习惯|偏好|喜好)|"
    r"\b(?:my preferences?|my usual|as usual)\b",
    re.I,
)
_FOR_SPEAKER = re.compile(
    r"(?:替|给|帮|代|为)我(?:自己|本人)?(?:来|直接|最后|自行)?"
    r"(?:挑|选(?!项)|定(?!义|时|制|位)|做主|拍板|决定|拿主意|做决定)"
    r"|(?:挑|选)一[个项种款]给我|合我(?:的)?心意"
)
_VETO = re.compile(
    r"(?:别|不|禁|忽略|跳过|无关).{0,12}(?:偏好|习惯|历史|常用|口味|喜好|记忆|以前|过去|平时)"
    r"|(?:给|为|替|供|送)(?!我|出|你|自己).{1,8}(?:选|用|挑|决定|定|准备)"
)
_EFFECTIVE = re.compile(
    r"^\s*(?:从现在(?:开始|起)?|从今(?:天)?起|以后|往后|今后)"
    r"(?=[，,。；;\s]*(?:我|本人|自己|请|每次|都|默认))"
)


def declaration_frame(text: str, frame: dict) -> dict:
    """An initial effective date marker is not a recurring eligibility test.

    Only an exact, unique prefix may be discarded. A time relative to an
    event (e.g. after work), an interval or any other condition survives.
    """
    prefix = _EFFECTIVE.match(text)
    if not prefix:
        return frame
    cue = prefix[0].strip()
    if text.count(cue) != 1 or cue not in frame["conditions"]:
        return frame
    return dict(frame, conditions=[t for t in frame["conditions"] if t != cue])


@dataclass(frozen=True, slots=True)
class Mandate:
    decision: Decision
    control: bool
    persistence: bool
    reference: bool
    speaker_request: bool

    @property
    def reading_only(self) -> bool:
        # Leave actual corrections and positional choices to lineage. Controls
        # (including a compound control + presentation) always get precedence.
        return not (self.control or self.persistence) and (
            self.decision.mode in {"list", "compare", "advise"}
            or self.reference
            and self.decision.mode != "fixed"
        )

    @property
    def may_apply(self) -> bool:
        return (
            self.decision.personal
            and self.decision.delegated
            and not self.control
            and not self.decision.condition_spans
        )

    @property
    def needs_scope(self) -> bool:
        """Request a value-blind beneficiary check, never authorize a retry."""
        d = self.decision
        return bool(
            self.speaker_request
            and d.delegated
            and not d.personal
            and d.audience == "unknown"
            and not d.condition_spans
            and d.reason == "unconfirmed_beneficiary"
            and not (self.persistence or self.control)
        )

    @property
    def advice_only(self) -> bool:
        return bool(
            self.reading_only
            and self.reference
            and self.decision.mode == "advise"
            and self.decision.audience == "self"
            and not self.decision.condition_spans
        )

    def accepts_declaration(self, text: str, value: str) -> bool:
        if not self.persistence and (self.reference or self.reading_only):
            return False
        if self.decision.mode in {"advise", "compare", "list", "delegate"}:
            # No inference of permanence from a candidate set in a request.
            if not self.persistence:
                return False
            return any(
                value in c and _PERSIST.search(c)
                for c in re.split(r"[。！？!?\n]", text)
            )
        return True


def bind(decision: Decision, text: str) -> Mandate:
    return Mandate(
        decision,
        bool(signals._STOP.search(text) or signals._FORGET.search(text)),
        bool(_PERSIST.search(text)),
        bool(_REFERENCE.search(text)),
        bool(_FOR_SPEAKER.search(text) and not _VETO.search(text)),
    )
