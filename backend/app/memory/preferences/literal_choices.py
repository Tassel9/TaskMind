"""Bind a short personal choice to a named attribute and the actual display.

Only a literal single-attribute offer can skip model-based field extraction.
The host still checks the displayed turn, ownership, independent decision,
usage context, consent, revision and replay fences before committing.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from hashlib import sha256

from . import delivery, policy, signals

_OFFER = re.compile(
    r"(?:我(?:自己|本人)?(?:使用|用|自用|个人用)?的|自用的)"
    r"(?P<scope>[\w·-]{2,20}?)(?:[，,。]|的)"
    r"(?P<field>[\w·-]{2,12}?)(?:可选(?:项)?(?:为|是|有)?|有|候选为|[：:])"
    r"(?P<options>[^，,。；;！!\n]{3,100})[，,。；;]\s*"
    r"(?:(?:其余|其他)?条件(?:都|均)?相同[，,。；;]\s*)?"
    r"(?P<display>[^！？!?\n]{1,90})"
)
_AMBIGUOUS = re.compile(
    r"不能|必须|只能|缺货|售罄|只剩|不可|限制|默认|推荐|已选|预选|指定|代选|优先|"
    r"或者是|不要|排除|除外|其他人|礼物|送给|代人|给他|给她|他们|她们|我们|"
    r"价格|金额|预算|费用|[0-9]+元|[0-9]+块|取消|不选|剩下|还有|以及|"
    r"同事|朋友|同学|客户|家人|小孩|孩子|父亲|母亲|团队|公司|公开|样品"
)
_DISPLAY = re.compile(
    r"请|麻烦|按(?:照)?(?:这个|我给的|给出|给定|原|上述)?的?(?:顺序|次序)|按原序|原样|"
    r"供我|给我|让我|由我|我自己|自己|我|挑选|选择|选项名(?:称)?|选项|选|挑|决定|"
    r"展示|列出来|列出|列一下|列|逐行|分行|分两行|每行|一行|两行|一个|一项|"
    r"名称|名字|原名|只|仅|写|回答|回复|输出|各|每项|每个|不要编号|不用解释|"
    r"不推荐|不用推荐|不要推荐|不加说明|[，,。；;.\s]"
)
_LITERAL = re.compile(
    r"(?:我)?(?:就|还是|决定)?(?:选(?:择)?|要|用|挑|定)?"
    r"(?P<value>[\w·-]{1,24}?)(?:了|吧|好了)?[。！!.]?"
)
_ORDINAL = re.compile(
    r"(?:我)?(?:就|还是|决定)?(?:选(?:择)?|要|用|挑|定)?"
    r"第(?P<n>[一二三四五六七八1-8])(?:个|种|款|项|条)?(?:了|吧)?[。！!.]?"
)


class VerifiedChoice(signals.Proposal):
    """Only constructed from a literal offer, never from model output."""


def option_digest(options: Sequence[str]) -> str:
    # Literal labels cannot include NUL. Keep no other options in the ledger.
    return sha256("\0".join(sorted(options)).encode()).hexdigest()


def strict_match(text: str, rows: Sequence[dict]) -> dict | None:
    """After authorization and the independent use check, bind an open field.

    Account for the entire request. Extra clauses, alternative uses and
    mismatched option sets must go through ordinary applicability checks.
    """
    if (
        len(text) > 240
        or _AMBIGUOUS.search(text)
        or signals.exception(text)
        or signals.has_intent(text)
        or delivery._RESTRICTED.search(text)
    ):
        return None
    options = delivery.delegated_options(text)
    if not options:
        return None
    digest = option_digest(options)
    names = r"\s*(?:、|和|与|或者|或)\s*".join(map(re.escape, options))
    matches = []
    for row in rows:
        if (
            row.get("choice_set") != digest
            or row["value"] not in options
            or row.get("aliases")
            or row.get("exclusions")
        ):
            continue
        scope, field = re.escape(row["scope"]), re.escape(row["field"])
        if re.fullmatch(
            rf"(?:给)?我(?:自己用|本人用|自用|个人用)的{scope}"
            rf"(?:[，,]{field}(?:有|可选)|(?:挑|选)一[种个款]{field}[，,]可选)"
            rf"{names}[，,。](?:其他|其余)(?:条件)?(?:都|均)?相同[，,。]"
            r"(?:请|麻烦)?(?:帮我|替我|你来)(?:选|挑)一[种个款项][，,]"
            r"(?:只|仅)(?:回|答|回复|回答|输出)(?:原名|名称|选项名)[。.]?",
            text.strip(),
        ):
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


def parse(
    request: str, visible: str, reply: str, catalog: Sequence[dict]
) -> signals.Proposal | None:
    """No guessing of motives, names, implicit alternatives or quoted replies."""
    if not request or not visible or len(request) > 240 or len(reply) > 40:
        return None
    if any(
        signals.private_or_unsafe(s) or signals.exception(s) or signals.has_intent(s)
        for s in (request, visible, reply)
    ):
        return None
    request = request.strip()
    offer = _OFFER.fullmatch(request)
    if not offer:
        return None
    scope, field, raw, display = offer.groups()
    if (
        not signals.usable_labels(scope, field)
        or not policy.eligible(request[: offer.start("display")])
        or _AMBIGUOUS.search(scope + field + raw)
        or re.search(r"和|与|或|及|[、]", field)
        or not re.search(r"列|展示|每行|逐行|分行", display)
        or _DISPLAY.sub("", display)
    ):
        return None
    options = re.split(r"\s*(?:、|和|与|或者|或)\s*", raw)
    if (
        not 2 <= len(options) <= 8
        or len(set(options)) != len(options)
        or visible.strip().splitlines() != options
        or any(
            not re.fullmatch(r"[\w·-]{1,24}", name)
            or not signals.safe_label(name)
            or name in scope
            or name in field
            or _ORDINAL.fullmatch(name)
            for name in options
        )
    ):
        return None
    answer = reply.strip()
    if ordinal := _ORDINAL.fullmatch(answer):
        number = ordinal["n"]
        index = (
            int(number) - 1 if number.isdigit() else "一二三四五六七八".index(number)
        )
        if index >= len(options):
            return None
    elif literal := _LITERAL.fullmatch(answer):
        possible = [x for x in options if x in (answer, literal["value"])]
        if len(possible) != 1:
            return None
        index = options.index(possible[0])
    else:
        return None
    targets = [
        n
        for n, row in enumerate(catalog, 1)
        if (row["scope"], row["field"]) == (scope, field)
    ]
    if len(targets) > 1:
        return None
    return VerifiedChoice(
        kind="choose",
        scope=scope,
        field=field,
        basis=scope,
        value=options[index],
        options=options,
        selected=index + 1,
        quote=reply,
        target=targets[0] if targets else 0,
    )
