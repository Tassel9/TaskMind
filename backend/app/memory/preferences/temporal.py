"""D4 read-side disambiguation. Never use the matching query for learning.

An adverb can scope the act of delegating or change the desired outcome.
Strip it only when the original text already delegates a free choice to the
assistant and supports a self beneficiary. All offsets refer to the original.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from app.decision import Decision, _unquoted, assess

from . import mandate, signals


@dataclass(frozen=True, slots=True)
class Temporal:
    decision: Decision
    query: str
    incidental: bool = False
    override: bool = False


_TURN = re.compile(r"这一次|这次|这回|本次|今天")
_EXCEPTION = re.compile(
    r"仅(?:限于?|此)?(?:这次|本次|这回|今天|一次)|只(?:限于?|有|是)?(?:这次|本次|这回|今天)"
    r"|就这一次|破例|例外|临时|暂时|只限|这一次就|(?:本次|这次|这回|今天)(?:特例|例外|破例)"
)
_CHANGE = re.compile(
    r"(?:改|换)(?:用|成|为|回)|照我说|选定|已经定|已定|就(?:用|要|选)|指定|不按|不同于|"
    r"别按|先用|先选|不要用|不想用|只(?:要|用|选)(?!(?:选中的?|一个)?(?:选项名|名称|名字|原名))|"
    r"(?:这次|本次|这回|今天)(?:我)?(?:还是|要|就)?(?:选(?!项)|用|要(?!你|请))"
)
# A bare "choose for me" can be about somebody else. Evidence of taking part
# belongs to the speaker and must be independent of the request to the agent.
_PARTICIPANT = re.compile(
    r"我(?:一个人|独自|亲自|要自己|会自己|想自己|准备自己|打算自己)"
    r"(?!帮|替|给|为|挑|选|定|决定|拿主意|做主|做决定|拍板)"
    r"|我(?:周末|工作日|平时|平常|今天|晚上|早上|明天)?自己(?:去|来)(?!选|挑|拍板|做主|决定|做决定)"
    r"|我都(?:会|能|常|爱)[\u4e00-\u9fff](?=[，。！？；,！\s]|$)"
    r"|我(?:都|两[个种项款]都)(?:能|会|爱|常|喜欢|愿意|可以)(?:用|使|吃|喝|穿|戴|乘|坐|读|看|听|玩|参加|体验|试)"
    r"|(?:都|两[个种项款]都)适合我(?:本人|自己)?(?:用|使用|吃|穿|参加|体验)"
    r"|(?:按|依照|根据|照着?)我(?:本人|自己)?(?:平时|一贯)?的(?:喜好|偏好|习惯|口味)"
)
_UNSAFE_ROLE = re.compile(
    r"别人|他人|他用|她用|他们|她们|对方|大家|我们|赠送|送人|团体|团购|代选给|送给|转交|"
    r"接待|公共|共用|访客|客人|长辈|小孩|同伴|室友|搭档|老师|学员|亲友|来宾|受众|"
    r"不是我|非本人|非自用|(?:给|替|供|为)(?:他|她)|(?:他|她)(?:的|自己|本人)|"
    r"谁用|谁的|使用者|(?:不用|不要|别|不必|无需|跳过|忽略).{0,10}(?:习惯|偏好|口味|喜好|记忆)"
)
_CAUTION = re.compile(
    r"撤回|收回|等等|等一下|等下|慢着|算了|改主意|不准|先别|转念|"
    r"自己(?:来|做|作)?(?:决定|拍板|挑|选)|我来决定|仅供|参考一下|"
    r"最多|最少|上限|下限|不得|合格|符合要求|唯一|可行|不能|只剩|不够|不足|"
    r"只在|仅在|截止|限时|赶在|之前完成|得在|来得及|过了.{0,8}就|在.{0,10}之内|"
    r"今天(?:的|有|得|先|只)|暂时|这周|本周|这几天|这两天|现在先"
)
# The cue must attach directly to the delegation, never to a place, purpose,
# time range, object name, price, or candidate. Only remove the matched span.
_HEAD = re.compile(
    r"(?:我)?(?:想|还是|想要|就|全|来|决定)?(?:请|让|想让|要|委托|麻烦|由)?"
    r"(?:(?:你(?:来|直接|全权|自己)?(?:[帮替给为]我)?|[帮替给为]我)"
    r"(?:选(?!项)|挑|定(?!时|位)|拍板|决定|做主|拿主意|做决定)"
    r"|听你的|交给你|我的(?:决定|选择)交给你)"
    r"|[\u4e00-\u9fff]哪[一种项个款条](?:由你|交给你)"
)
_BOUNDARY = re.compile(r"(?:^|[，。；！？、,;!?\s])(?:我|请|那|那就)?$")
_FREE = re.compile(
    r"(?:都|均)(?:行|可以|接受|合适|适用|能|可|没问题|无所谓)|"
    r"(?:哪(?:个|种|款|项)|什么)都|随你|没有(?:别的|其他|额外)?要求"
)


def resolve(text: str, decision: Decision) -> Temporal:
    """Classify this turn for read-only matching, preserving the original request."""
    if not text or len(text) > 2000:
        return Temporal(decision, text)
    raw = _unquoted(text)
    if raw is None:
        return Temporal(decision, text)
    turns = list(_TURN.finditer(raw))
    override = bool(
        _EXCEPTION.search(raw)
        or (turns and (decision.mode == "fixed" or _CHANGE.search(raw)))
    )
    scope = mandate.bind(decision, text)
    if (
        override
        or not decision.delegated
        or decision.mode != "delegate"
        or decision.audience == "other"
        or decision.condition_spans
        or scope.control
        or scope.persistence
        or signals.private_or_unsafe(text)
        or _CAUTION.search(raw)
        or _UNSAFE_ROLE.search(raw)
    ):
        return Temporal(decision, text, override=override)
    if not decision.personal:
        participant = _PARTICIPANT.search(raw)
        if (
            decision.audience != "unknown"
            or decision.reason != "unconfirmed_beneficiary"
            or not participant
        ):
            return Temporal(decision, text)
        decision = replace(
            decision,
            personal=True,
            reason="speaker_participates",
            audience="self",
            audience_span=participant.span(),
        )
    eligible = [
        m
        for m in turns
        if _BOUNDARY.search(raw[: m.start()]) and _HEAD.match(raw, m.end())
    ]
    # A stand-alone discourse marker cannot describe a candidate. Require
    # independent evidence that the speaker left both options open.
    detached = [
        m
        for m in turns
        if m[0] != "今天"
        and _BOUNDARY.search(raw[: m.start()])
        and re.match(r"\s*[,，]", raw[m.end() :])
        and _FREE.search(raw)
    ]
    if len(eligible) > 1 or len(detached) > 1 or not (eligible or detached):
        return Temporal(decision, text)
    query = text
    for marker in sorted(eligible + detached, key=lambda v: v.start(), reverse=True):
        query = query[: marker.start()] + query[marker.end() :]
    if signals.exception(query) or not assess(query).delegated:
        return Temporal(decision, text)
    return Temporal(decision, query, incidental=True)
