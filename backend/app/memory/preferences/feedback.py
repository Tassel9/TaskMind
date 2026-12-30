"""P2 feedback attribution for a verified pair of turns.

Only the host can tell whether the user saw alternatives or an assistant's
single decision. Reconcile that distinction before the normal evidence checks.
Nothing in this module authorizes a write, authenticates a reply or sets scope.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import partial

from app.models.registry import ModelAdapterRegistry

from . import literal_choices, policy, signals
from .diagnostics import note

# Delimit an edit of the previous result before an independent new request.
# The main chat still receives the complete utterance.
_ANOTHER = re.compile(
    r"[，,。；;！!\n]\s*(?:顺便|另外|同时|再帮我|然后|此外|并且|另起)"
    r"[^，,。；;！!\n]{0,18}?(?:起草|写|拟|做|设计|生成|准备|制作|整理|新建)"
)
_SWITCH = re.compile(
    r"(?P<prefix>[^，。？！；,.!?;\n]{0,20}?)"
    r"(?:改[成用为选]|换[成用为]|改选为|改选成)\s*"
    r"(?P<replacement>[^，。？！；,.!?;\n]{1,40}?)(?:吧|啦)?"
)
_POLITE = re.compile(r"^(?:请你|请|我|想|还是|帮我|麻烦|能否|再|就|给我|要|把|将)*")
_REFERENT = re.compile(
    r"(?:这|那|刚才的?|上面的?|前面的?|该)(?:一)?"
    r"(?:个|项|种|款|处|部分|选择|结果|选项|方案|答案|决定|设置)"
)
_OUTPUT = re.compile(
    r"(?:只|仅)(?:要|需)?(?:写|回|回复|回答|给|输出|保留|返回)"
    r"(?:出|我)?(?:选项|所选项|答案|结果|名称|名字|取值|内容)(?:名|名称|名字|本身)?"
)
_DELEGATED = re.compile(
    r"(?:帮我|给我|你来|请你|替我|由你|请)(?:从|在)?[^。；!?！？\n]{0,48}?"
    r"(?:选|挑|定一个|决定|推荐|做主)"
    r"|(?:选|挑)(?:其中)?一(?:种|个|款|项|样)|选哪个|推荐哪|怎么选"
)
_CONSTRAINED = re.compile(
    r"(?:只能|只许|只可|必须)(?!只?(?:写|给|回复|回|输出|选一|挑一))|"
    r"不得|不可用|禁止|售罄|缺货|(?<!未)指定|已定|已选|"
    r"被迫|强制|不能选|不要选|不允许|排除|没法选|按要求|照抄|原样"
)
_FIXED = re.compile(
    r"(?:已(?:经)?(?:决定|选定|定好|选好)|就|只|务必|必须|指定"
    r"|(?<![帮替给让由])我(?:选定|决定|确认|选择|选|要用))"
    r"(?:用|选|选择|定为|选定|要|按|是|为|了)*\s*$"
)
_RECOMMENDATION = re.compile(
    r"^(?:我|我的)?(?:推荐|建议|首选|选定|选择|我选|预选|默认)"
    r"(?:你|您)?(?:选择|选|采用|用)?[：: \t*]*"
)
_JOIN = r"\s*(?:和|或(?:者)?|还是|与|、|/|还是选|二选一|，|,)\s*"
_TRIM = " \t\r\n。.!！*`“”「」"


def current_requirement(text: str, value: str) -> bool:
    """A habitual activity can contain a one-off selection of a new attribute."""
    if not value:
        return False
    lasting = re.compile(
        r"以后|今后|往后|从今|将来|下次|每次|一律|长期|始终|固定|永久|默认|记住"
    )
    committed = re.compile(
        r"(?:已(?:经)?|刚刚?|刚才)(?:选定|定为|决定|确定|指定|选好|选了|定好)"
        r"(?:了|为|是|用|要|选择|使用|采用|[“「\s])*" + re.escape(value)
    )
    return bool(committed.search(text) and not lasting.search(text))


def _fragment(text: str) -> str:
    match = _ANOTHER.search(text)
    if match and re.search(r"改|换|纠正|重写", text[: match.start()]):
        note("attribution", "separate_edit")
        return text[: match.start()].strip()
    return text


def _specified(request: str, answer: str) -> bool:
    if not answer or len(answer) > 40:
        return False
    return any(
        _FIXED.search(request[: m.start()])
        for m in re.finditer(re.escape(answer), request)
    )


def observation(previous: str, visible: str, text: str, value: str) -> str | None:
    """Veto new independent corrections, never supersede a linked revision."""
    if not previous or not visible or not value:
        return "unverified_parent"
    if signals.exception(text) or signals.exception(previous):
        return "temporary"
    if re.search(r"(?:不(?:要|再|想|能|用)?|别|没(?:有)?|无需)(?:再)?(?:改|换)", text):
        return "negated_change"
    if not policy.eligible(previous):
        return "no_free_decision"
    old = visible.strip(_TRIM)
    if old == value or (
        (lead := _RECOMMENDATION.match(old))
        and re.match(re.escape(value) + r"(?:$|[，。；\n,.!！*])", old[lead.end() :])
    ):
        return "repeated_instruction"
    if _specified(previous, value):
        return "instruction_repeated"
    if _specified(previous, old) or _CONSTRAINED.search(previous):
        return "requested_revision"
    if value not in _fragment(text):
        return "unbound_correction"
    return None


def _replacement(previous: str, visible: str, text: str) -> str | None:
    """One explicitly requested substitution of two genuine prior options."""
    old = visible.strip(_TRIM)
    if (
        not old
        or len(old) > 40
        or "\n" in old
        or not signals.safe_label(old)
        or not _DELEGATED.search(previous)
        or signals.has_intent(text)
    ):
        return None
    parts = [s.strip() for s in re.split(r"[，。！？；,.!?;\n]", text) if s.strip()]
    if len(parts) == 2 and _OUTPUT.fullmatch(parts[1]):
        parts.pop()
    if len(parts) != 1 or not (swap := _SWITCH.fullmatch(parts[0])):
        return None
    subject = _POLITE.sub("", swap["prefix"].strip())
    if subject and not _REFERENT.fullmatch(subject):
        if (
            subject not in previous
            or not 2 <= len(subject) <= 12
            or re.search(r"不|别|无|没|假|如果|再|[他她]", subject)
        ):
            return None
    new = swap["replacement"].strip(_TRIM)
    if not signals.safe_label(new) or observation(previous, visible, text, new):
        return None
    # A list copied from previous_request by the classifier is not evidence
    # of what the assistant showed. Locate both values in the user's offer.
    a, b = re.escape(old), re.escape(new)
    pair = (
        r"(?:^|[^\w]|可选|有|是|为|从|在|选|挑|用|包括)"
        rf"(?:{a}{_JOIN}{b}|{b}{_JOIN}{a})"
        r"(?=$|[^\w]|之间|二选一|中|里|选|挑|任选|都|均|这两|两种)"
    )
    if not re.search(pair, previous):
        return None
    return new


def _complete_choice(p: signals.Proposal, *, text: str) -> signals.Proposal:
    """Recover only a missing literal. Normal option and quote checks still run."""
    if (
        p.kind == "choose"
        and not p.value
        and 1 <= p.selected <= len(p.options)
        and (not p.quote or p.quote in text)
    ):
        selected = p.options[p.selected - 1].strip()
        if (
            selected
            and len(selected) <= 40
            and selected in text
            and sum(option in text for option in p.options) == 1
        ):
            note("attribution", "literal_choice")
            return p.model_copy(update={"value": selected})
    return p


def _reconcile(
    p: signals.Proposal, *, previous: str, visible: str, text: str, replacement: str
) -> signals.Proposal:
    if p.kind not in ("choose", "correct", "none"):
        return p
    if p.kind == "none":
        # Empty labels require the existing, direction-blind scope pass.
        # No target or field from an abstention can be used.
        p = signals.Proposal()
    elif p.value.strip(_TRIM) != replacement or (p.quote and p.quote not in text):
        note("attribution", "disputed_replacement")
        return signals.Proposal()
    elif (
        p.kind == "choose"
        and p.options
        and (
            not 1 <= p.selected <= len(p.options)
            or p.options[p.selected - 1] != replacement
            or visible.strip(_TRIM) not in p.options
        )
    ):
        note("attribution", "disputed_replacement")
        return signals.Proposal()
    if any(
        v in label
        for v in (replacement, visible.strip(_TRIM))
        for label in (p.scope, p.field)
    ):
        note("attribution", "direction_as_label")
        return signals.Proposal()
    note("attribution", "assistant_choice")
    if p.kind == "correct":
        # The action was classified correctly already. Keep its own quote
        # and labels for the normal grounder instead of relabelling it.
        return p
    return p.model_copy(
        update=dict(
            kind="correct",
            quote=text,
            value=replacement,
            options=[],
            selected=0,
            scope=p.scope if signals._in_source(p.scope, previous) else "",
            field=p.field if signals._in_source(p.field, previous) else "",
        )
    )


async def analyze(
    registry: ModelAdapterRegistry,
    provider: str | None,
    model: str | None,
    text: str,
    previous: str,
    visible: str,
    catalog: Sequence[dict],
    *,
    detailed: bool = False,
) -> signals.Proposal:
    """Resolve exact offers locally and classify other feedback with the model."""
    if (
        any(signals.private_or_unsafe(s) for s in (text, previous, visible))
        or signals.exception(text)
        or (signals.exception(previous) and not signals.has_intent(text))
    ):
        note("attribution", "excluded_turn")
        return signals.Proposal()
    literal = literal_choices.parse(previous, visible, text, catalog)
    if literal is not None:
        note("attribution", "verified_literal_choice")
        return literal
    fragment = _fragment(text) if previous and visible else text
    replace = _replacement(previous, visible, fragment)
    attribute = (
        partial(
            _reconcile,
            previous=previous,
            visible=visible,
            text=fragment,
            replacement=replace,
        )
        if replace
        else partial(_complete_choice, text=fragment)
    )
    result = await signals.analyze(
        registry,
        provider,
        model,
        fragment,
        previous,
        visible,
        catalog,
        detailed=detailed,
        attribute=attribute,
    )
    if (
        replace
        and result.kind == "correct"
        and any(
            v in label
            for v in (replace, visible.strip(_TRIM))
            for label in (result.scope, result.field)
        )
    ):
        # Also check labels returned by the independent recovery pass.
        note("attribution", "direction_as_label")
        return signals.Proposal()
    return result
