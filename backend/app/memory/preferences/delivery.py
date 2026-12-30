"""Narrow, source-bound delivery checks. No model calls, writes or task access.

A missing contract is an abstention. A direction never authorizes a tool,
creates a fact or overrides a current instruction. Only a uniquely parsed,
already correct payload may be re-serialized without another inference.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from decimal import Decimal
from fractions import Fraction

from . import policy, signals

YES, NO, UNKNOWN = "pass", "fail", "unknown"


@dataclass(frozen=True)
class Check:
    task: str = UNKNOWN
    direction: str = UNKNOWN
    format: str = UNKNOWN

    @property
    def ok(self) -> bool:
        return self.task == self.direction == self.format == YES

    @property
    def failed(self) -> bool:
        return NO in (self.task, self.direction, self.format)

    def record(self) -> dict:
        return asdict(self)


def verdict(ok: bool) -> str:
    return YES if ok else NO


# SI conversions use exact rational arithmetic. Never round away a discrepancy.
_UNITS = {
    "毫升": ("volume", 1),
    "升": ("volume", 1000),
    "立方厘米": ("volume", 1),
    "毫克": ("mass", 1),
    "克": ("mass", 1000),
    "千克": ("mass", 1000000),
    "毫米": ("length", 1),
    "厘米": ("length", 10),
    "米": ("length", 1000),
    "千米": ("length", 1000000),
}
_QUANTITY = re.compile(
    r"(?<![\d.,+\-/])(\d{1,12}(?:\.\d{1,9})?)\s*("
    + "|".join(sorted(_UNITS, key=len, reverse=True))
    + r")"
)
_PRECISION = re.compile(r"(?:保留|精确到)\s*([0-9一二两三四五六])\s*位小数")
_ENUM = re.compile(r"^\s*(?:[-•*]\s+|(?:\d{1,2}|[一二三四五六])[、.）)]\s*)")
_CHOOSE = re.compile(
    r"(?:帮我|请你|你来|替我|给我|请|由你)[^。；！？\n]{0,35}?"
    r"(?:选|挑|决定|推荐|定一个|做主)|(?:选|挑)(?:其中)?一[项个款种样]"
)
_RESTRICTED = re.compile(
    r"不能|不要选|不要用|不选|不用|别选|排除|不得|只能选|已(?:经)?(?:选|决定|确定|定)"
    r"|就选|必须选|指定|优先|限定|最适合|如果|除非|前提|条件是|更适合|更便宜|最便宜|预算"
    r"|按原顺序|顺序不变|按给出|禁止|不可|仅有|缺货|售罄|换成|改用|只用|仅用|最优"
    r"|别用|不要把|不考虑|仅限|不允许|不接受|仅可|最小|最大|先选|并且|顺便|另外"
    r"|必须|我想要|我选好|倾向|更喜欢|按要求|要的是|决定用|选第|选前者|选后者|务必"
    r"|不选用|避开|不含|拒绝|请用|请选用|固定用|改成|不得|不要推荐|无需推荐"
)
_SINGLE = re.compile(
    r"(?:只|仅)(?:要|需)?(?:回答|回复|回|答|写|输出|给出|返回|保留)"
    r"(?:一个|所选的?|所选项的?)?(?:选项(?:名(?:称)?)?|名称|名字|选中项|取值)"
)
_SINGLE_OUTPUT = re.compile(
    r"(?:仅|只)(?:需|要|用|管)?(?:回复|答复|回答|回|答|列出|写出?|给出?|返回|发|报出?|输出|保?留)"
    r"(?:所选(?:的)?|最终(?:的)?|一个|一项|该项的?|它的|选中的?)?"
    r"(?:候选项?|选项|所选项|款式|结果)?(?:的)?(?:原名|名称|名字|名|原文|选项|取值)"
    r"|(?:原名|名称|选项名)(?:即可|就好|就行)"
)
_ARRAY = re.compile(
    r"(?:只|仅)(?:需)?(?:输出|返回|写|给出)(?:一个)?"
    r"(?:含|包含|仅含|只含|带)(?:有)?(?:一|1)个(?:选项名(?:称)?|名称|选项)的?\s*"
    r"JSON\s*数组",
    re.I,
)
_LIST = re.compile(
    r"(?:可选|选项(?:为|是)?|包括|有|从|在|候选(?:为|是)?|[：:])\s*"
    r"([\w·\-/、 ]{3,200}?)"
    r"(?=之间|当中|里面|[里中](?:帮|挑|选|给|为|替|请)|二选一|[，。；！？,.!?\n]|$)"
)
_SEP = re.compile(r"\s*(?:或者|还是|和|与|或|、|/)\s*")
_REMIND = re.compile(
    r"(?:请|帮我|还是|请你|再|麻烦|我说过)*"
    r"(?:改成|换成|改用|换用|改为|用|选|应该是|我要的是|请用)\s*"
    r"(?P<value>[^，。？！；,.!?;\n]{1,40}?)"
    r"(?:吧)?(?:[，,](?:只|仅)(?:回|写|答|输出|返回|回复|回答)"
    r"(?:选项名(?:称)?|名称|数值和单位|数字和单位|含一个选项名的\s*JSON\s*数组))?[。.!！]?"
)


def reminder(text: str, value: str) -> bool:
    if signals.has_intent(text) or signals.exception(text):
        return False
    match = _REMIND.fullmatch(text.strip())
    return bool(match and match["value"].strip() == value)


def _bounded_options(text: str) -> tuple[str, ...]:
    """Resolve nested introducers only when one list has explicit boundaries.

    A word inside a field name or option can itself look like a list prefix.
    Never collapse two independent lists or prefer the one containing a goal.
    """
    spans = []
    bounded = []
    for intro in re.finditer(r"可选|选项|包括|有|从|在|候选|[：:]", text):
        match = _LIST.match(text, intro.start())
        if not match or not _SEP.search(match[1]):
            continue
        spans.append(match.span(1))
        if intro[0] in ("可选", "包括", "：", ":") or (
            intro[0] in ("在", "从")
            and text[match.end() :].startswith(("里", "中", "之间", "当中"))
        ):
            bounded.append(match)
    if len(bounded) != 1:
        return ()
    [match] = bounded
    # Overlapping interpretations must share the same end. A second list
    # anywhere else makes the entire choice ambiguous.
    if any(end != match.end(1) for _, end in spans):
        return ()
    raw = match[1].strip()
    if "、" in raw:
        parts = tuple(x.strip() for x in raw.split("、"))
        if any(re.search(r".(?:和|与|或|/).", x) for x in parts):
            return ()
    else:
        parts = tuple(_SEP.split(raw))
    if (
        2 <= len(parts) <= 8
        and len(set(parts)) == len(parts)
        and all(1 <= len(v) <= 24 and signals.safe_label(v) for v in parts)
    ):
        return parts
    return ()


def options(text: str, *, bounded: bool = False) -> tuple[str, ...]:
    # Find a single enumeration. Try overlapping introductions ("我在...可选").
    groups = set()
    for start in re.finditer(r"可选|选项|包括|有|从|在|候选|[：:]", text):
        if match := _LIST.match(text, start.start()):
            parts = tuple(_SEP.split(match[1].strip()))
            if (
                2 <= len(parts) <= 8
                and all(1 <= len(v) <= 24 and signals.safe_label(v) for v in parts)
                and len(set(parts)) == len(parts)
            ):
                groups.add(parts)
    if len(groups) == 1:
        return groups.pop()
    return _bounded_options(text) if bounded else ()


def delegated_options(text: str) -> tuple[str, ...]:
    """An additional closed form requires a count and separate member clauses."""
    if names := options(text, bounded=True):
        return names
    counts = re.findall(
        r"(?:有|共)([二两三四五六七八2-8])(?:种|个|款|项)(?:选择|选项|候选项?|备选项?)",
        text,
    )
    if len(counts) != 1 or re.search(r"还可|另有|例如|比如|等[，。；]|以及", text):
        return ()
    from .redisplay import original_options

    names = original_options(text)
    count = counts[0].replace("两", "二")
    size = int(count) if count.isdigit() else "一二三四五六七八".index(count) + 1
    if (
        len(names) != size
        or len(set(names)) != size
        or not all(
            len(n) <= 24
            and signals.safe_label(n)
            and re.search(
                r"(?:^|[，。；,;\n])\s*(?:另)?一[个种项款](?:是|为)"
                + re.escape(n)
                + r"(?=$|[，。；,;\n])",
                text,
            )
            for n in names
        )
    ):
        return ()
    return names


def quantity(match: re.Match) -> tuple[str, Fraction]:
    dimension, scale = _UNITS[match[2]]
    return dimension, Fraction(Decimal(match[1])) * scale


@dataclass(frozen=True)
class Contract:
    kind: str
    wanted: str
    choices: tuple[str, ...] = ()
    amount: tuple[str, Fraction] | None = None
    digits: int | None = None

    def assess(self, answer: str) -> Check:
        # Closed choices accept only wrappers around an exact safe literal.
        # Never send the wrapper (or any draft) to the retry request.
        if (
            not answer
            or len(answer) > 2000
            or (
                self.kind not in ("name", "array") and signals.private_or_unsafe(answer)
            )
        ):
            return Check()
        text = answer.strip()
        if self.kind == "quantity":
            match = _QUANTITY.fullmatch(text.rstrip("。"))
            if not match:
                return Check()
            precision = (
                self.digits is None or len(match[1].partition(".")[2]) == self.digits
            )
            return Check(
                verdict(quantity(match) == self.amount),
                verdict(match[2] == self.wanted),
                verdict(text == match[0] and precision),
            )
        if self.kind == "order":
            lines = text.splitlines()
            actual = tuple(_ENUM.sub("", line).strip() for line in lines)
            if not actual or any(line not in self.choices for line in actual):
                return Check()
            complete = sorted(actual) == sorted(self.choices)
            return Check(
                verdict(complete),
                verdict(actual == self.choices) if complete else UNKNOWN,
                verdict(lines == list(actual)),
            )
        value = self.read_choice(text)
        if value is None:
            return Check()
        fmt = text == value if self.kind == "name" else self._array(text) == value
        # Task correctness checks membership, independently of personalization.
        return Check(YES, verdict(value == self.wanted), verdict(fmt))

    def _array(self, text: str) -> str | None:
        if not text.startswith("["):
            return None
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            return None
        if isinstance(obj, list) and len(obj) == 1 and isinstance(obj[0], str):
            return obj[0]
        return None

    def read_choice(self, text: str) -> str | None:
        raw = text
        if m := re.fullmatch(r"```(?:json)?\s*\n(.+?)\n```", raw, re.I | re.S):
            raw = m[1].strip()
        parsed = self._array(raw)
        if parsed is not None:
            return parsed if parsed in self.choices else None
        for value in self.choices:
            if raw in (value, value + "。", f"**{value}**", f"`{value}`", f"“{value}”"):
                return value
        return None

    def render(self) -> str:
        if self.kind == "array":
            return json.dumps([self.wanted], ensure_ascii=False)
        if self.kind == "order":
            return "\n".join(self.choices)
        return self.wanted

    def formatting_only(self, check: Check) -> bool:
        return (
            self.kind != "quantity"
            and check.task == check.direction == YES
            and check.format == NO
        )

    def instruction(self) -> str:
        form = {
            "name": "只写所选项的原名，逐字输出，不加标点。",
            "array": "只输出一个 JSON 数组，唯一元素是所选项原名的字符串。",
            "order": "输出原有全部条目，按适用的排列顺序逐行列出，不加编号。",
            "quantity": "核对单位换算，保持原量值，按要求只写数字和单位。",
        }[self.kind]
        return (
            "请复核本轮答案并重新作答。当前要求优先。"
            "在用户允许的范围内落实上文已提供的适用偏好。"
            + form
            + "不要解释，不调用工具。"
        )


def single_name(prompt: str) -> bool:
    """Recognize a response form without establishing any delegation."""
    return bool(
        (_SINGLE.search(prompt) or _SINGLE_OUTPUT.search(prompt))
        and not _ARRAY.search(prompt)
        and not re.search(
            r"理由|解释|并且|同时|顺便|另[外附]|说明|分析|JSON", prompt, re.I
        )
    )


def contract(
    prompt: str, row: dict, *, bounded: bool = False, authorized: bool = False
) -> Contract | None:
    """Only validate closed tasks with explicit output boundaries."""
    if (
        len(prompt) > 500
        or not policy.eligible(prompt)
        or policy._blocked(prompt, row)
        or _RESTRICTED.search(prompt)
    ):
        return None
    value = row["value"]
    if (
        value in _UNITS
        and "单位" in prompt
        and re.search(
            r"(?:只|仅)(?:输出|写|回|返回|答)(?:数字|数值)(?:和|与|加|\+)?单位", prompt
        )
    ):
        numbers = list(_QUANTITY.finditer(prompt))
        if len(numbers) != 1 or not re.search(
            r"换算|折算|表示|单位.{0,6}(?:决定|选|定)", prompt
        ):
            return None
        remaining = _QUANTITY.sub("", prompt)
        if any(u in remaining for u in _UNITS) or re.search(
            r"约|大概|估算|半|[负万亿]", remaining
        ):
            return None
        precision = _PRECISION.search(remaining)
        if re.search(r"\d|小数|精度", _PRECISION.sub("", remaining)):
            return None
        digits = None
        if precision:
            digits = int(
                precision[1].translate(str.maketrans("一二两三四五六", "1223456"))
            )
        amount = quantity(numbers[0])
        dim, factor = _UNITS[value]
        if dim != amount[0] or (
            digits is not None and (amount[1] * 10**digits / factor).denominator != 1
        ):
            return None
        return Contract("quantity", value, amount=amount, digits=digits)
    offered = (
        delegated_options(prompt) if authorized else options(prompt, bounded=bounded)
    )
    if not offered:
        return None
    if (
        re.search(r"排序|排列|顺序", row["field"])
        and re.search(r"(?:每项一行|逐行|一行一个)", prompt)
        and re.search(r"不加编号|不要编号|无编号", prompt)
    ):
        wanted = tuple(value.split("、"))
        if sorted(wanted) == sorted(offered) and re.search(
            r"帮我排|顺序由你|你来排", prompt
        ):
            return Contract("order", value, wanted)
        return None
    if (
        (not authorized and not _CHOOSE.search(prompt))
        or value not in offered
        or any(
            prompt.count(v) != sum(item.count(v) for item in offered) for v in offered
        )
        or re.search(
            r"(?<![帮给替为])我(?:选|决定)|选定|理由|解释一下|仅供|都要|选两|两个以上",
            prompt,
        )
    ):
        return None
    plain, structured = _SINGLE.search(prompt), _ARRAY.search(prompt)
    if authorized and not structured:
        if not single_name(prompt):
            return None
        return Contract("name", value, offered)
    if bool(plain) == bool(structured):
        return None
    return Contract("name" if plain else "array", value, offered)
