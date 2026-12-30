"""Host-only execution checks for one delegated, reversible choice.

No retrieval, writes or model calls. Keep the evidence and option index local to
this turn. Matching an attribute does not itself delegate the current decision.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from app.decision import preference_conflicts

from . import delivery, policy, situations

# The speaker/requester need not be the end user. Require an affirmative personal
# role for enhanced execution, even if the matcher considered the use ordinary.
_PERSONAL = re.compile(
    r"我(?:自己|本人|个人|平常|平时|在家|家里|家|日常|自用|私用|的)"
    r"|本人(?:的|用)|自用|给自己|供自己|自己用|我[^，。；！？]{0,10}时用"
)
_OTHER = re.compile(
    r"他人|别人|另一个人|公用|公共|共用|集体|团体|团队|统一|外借|转赠|送人"
    r"|代选给|(?:替|供|给|送给|为)(?!我(?:自己|的|个人|本人)?|自己|本人)"
    r"[^，。；！？]{1,10}(?:的|用|挑|选)|非自用|不(?:是|给|供)我"
)
_CONFLICT = re.compile(
    r"不(?:想|要|能|可|适合|推荐|考虑|选|用)|别(?:挑|推荐|考虑|用|选)"
    r"|排除|除去|舍弃|避开|删去|改为|(?<![替给帮])我(?:最后|已经|已|就)?(?:定|选|挑|决定)"
    r"|前者|后者|第[一二三四五六七八1-8]个|定了|用不了|不行|不可用|无货"
    r"|只能|仅剩|只剩|限定|不能超过|低于|高于|不超过|至少|至多|价格|优先"
    r"|偏向|更想|不做推荐|只(?:展示|列出|比较)|供我|我自己(?:来)?(?:挑|选)"
    r"|代为|下单|购买|付款|转账|发送|提交|执行|预订|授权|删除"
)
_DELEGATE = re.compile(
    r"(?:帮我|替我|请你|你来|请|交给你|由你|给我)[^。；！？\n]{0,32}?"
    r"(?:挑|选(?:一|个|种|款|哪|出|择)|决定|推荐|定一个|做主)"
)


@dataclass(frozen=True)
class Observed:
    # None means no unique, safely recoverable choice. A shadow reading may
    # assist offline review, but can never supply a choice for a rewrite.
    index: int | None
    format: str
    shadow: int | None = None


def observe(text: str, choices: tuple[str, ...], kind: str) -> Observed:
    """No access to the user's goal. Check format even if choice is unknown."""
    if not text or len(text) > 2000:
        return Observed(None, delivery.UNKNOWN)
    reader = delivery.Contract(kind, "", choices)
    value = reader.read_choice(text.strip())
    if value is None:
        # Diagnostic only. Reject mixed, repeated, conditional and negated text.
        head, _, tail = text.strip().partition("\n")
        lead = reader.read_choice(head.strip())
        shadow = None
        if (
            tail
            and lead
            and re.match(r"^(?:理由|原因|说明)", tail.strip())
            and not re.search(r"不|别|除|但|如果|改|而是|其实|取消|否|另|推荐", tail)
            and not any(v in tail for v in choices)
        ):
            shadow = choices.index(lead)
        return Observed(None, delivery.NO, shadow)
    valid = (
        text.strip() == value
        if kind == "name"
        else reader._array(text.strip()) == value
    )
    return Observed(choices.index(value), delivery.verdict(valid))


@dataclass(frozen=True)
class DecisionSpec:
    entry_id: str
    revision: int
    choices: tuple[str, ...]
    target: int
    kind: str

    def compare(self, result: Observed) -> delivery.Check:
        if result.index is None:
            return delivery.Check(format=result.format)
        return delivery.Check(
            delivery.YES, delivery.verdict(self.target == result.index), result.format
        )

    def render_observed(self, result: Observed) -> str:
        if result.index is None:
            raise ValueError("Unknown selection")
        value = self.choices[result.index]
        return (
            json.dumps([value], ensure_ascii=False) if self.kind == "array" else value
        )

    def instruction(self) -> str:
        # Fixed strings only. Never echo the previous draft, option or memory.
        form = (
            "只写所选项的原名，逐字输出，不加标点。"
            if self.kind == "name"
            else "只输出一个 JSON 数组，唯一元素是所选项原名的字符串。"
        )
        return (
            "上次所选项与已匹配的个人偏好不一致。请重新核对本次选择。"
            "当前用户的指定、排除和可行条件优先。"
            "当候选均可行、用户把选择交给你时，沿用已匹配的个人取值，"
            "不要按普遍推荐重新排名。" + form + "不要解释，不调用工具。"
        )


def prepare(
    prompt: str, row: dict, *, ordinary: bool, authorized: bool = False
) -> tuple[DecisionSpec | None, str]:
    """Reasons prefixed by block_ veto a conflicting inferred hint before dispatch."""
    if row["source"] != "inferred":
        return None, "explicit"
    if not policy.eligible(prompt) or policy._blocked(prompt, row):
        return None, "block_unsafe"
    rule = delivery.contract(prompt, row, bounded=True, authorized=authorized)
    if rule and rule.kind not in ("name", "array"):
        return None, "other_task"
    if re.search(r"供我|不做推荐|不要推荐|(?:只|仅)(?:展示|列出|比较)", prompt):
        return None, "block_not_delegated"
    options = (
        delivery.delegated_options(prompt)
        if authorized
        else delivery.options(prompt, bounded=True)
    )
    if not options and not (
        delivery._SINGLE.search(prompt) or delivery._ARRAY.search(prompt)
    ):
        return None, "other_task"
    if (
        _OTHER.search(prompt)
        or not (authorized and ordinary)
        and (not situations.personal(prompt) or not _PERSONAL.search(prompt))
    ):
        return None, "block_audience"
    conflict = (
        preference_conflicts(prompt, _CONFLICT)
        if authorized and ordinary
        else _CONFLICT.search(prompt)
    )
    if conflict or delivery._RESTRICTED.search(prompt):
        return None, "block_constraint"
    if not authorized and not _DELEGATE.search(prompt):
        return None, "block_not_delegated"
    if not ordinary:
        return None, "block_scope"
    if not rule:
        # A free-form answer may use a grounded preference, without ever
        # acquiring a direction check or a retry from its output format.
        if authorized and row["value"] in options:
            return None, "unverified_output"
        return None, "block_ambiguous"
    return DecisionSpec(
        row["id"], row["revision"], options, options.index(row["value"]), rule.kind
    ), "eligible"
