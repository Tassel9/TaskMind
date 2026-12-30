"""Verify simple feasibility statements using only the current text.

There is no preference lookup, tool authorization or answer generation here.
Treat an unresolved bound as a reason to withhold a personal tie-break.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from operator import ge, gt, le, lt

from app.memory.preferences import signals


@dataclass(frozen=True, slots=True)
class Analysis:
    constrained: bool = False
    winner: str | None = None
    instruction: str = ""
    self_contained: bool = False


_CHECK = (
    "先按本轮原文逐项核对候选、指标、单位和限制。分别给出的数值按声明顺序对应。"
    "区分上限、下限及是否含等号，剔除不满足全部条件的项。"
    "不能用习惯替代可行性。资料不足、无解或多解时不要臆定唯一答案。"
    "只按用户要求返回结果，要求原名时保留名称，不输出检查过程。"
)
_UNRESOLVED = Analysis(True, instruction=_CHECK)
_NUM = r"\d{1,7}(?:\.\d{1,6})?"
_UNIT = r"(?:[a-zA-Z]{1,10}(?:/[a-zA-Z]{1,8})?|[%％]|[\u4e00-\u9fff]{1,6})"
_NUMBER = re.compile(_NUM)
_VALUE = re.compile(
    rf"(?P<label>[^\d\s,，、+~≈<>≤≥负\-−～至]{{0,20}}?)\s*(?P<num>{_NUM})\s*(?P<unit>{_UNIT})"
)
_CLAUSE = re.compile(r"[^，,。；;！？!?\n]+")
_SEPARATOR = re.compile(r"\s*(?:、|或者|和|与|或)\s*")
_LIST = re.compile(
    r"(?:选项|候选项?|备选项?|可选项)(?:有|为|是|包括|[：:])|可选|包括|有|[：:]"
)
_HARD = re.compile(
    r"不能|不得|不超过|不高于|不低于|不多于|不少于|不小于|不大于|至多|最多|最少|至少|"
    r"大于|小于|高于|低于|少于|多于|超过|上限|下限|以内|以上|以下|必须|硬要求|"
    r"预算|限制|限定|只剩|只有|仅剩|最高|最低|符合条件|满足要求|满足条件|可行|排除|不能选|"
    r"别选|不选|不要选|不考虑|不接受|不要用|不能用|不可用|没货|缺货|售完|售罄|"
    r"无货|已满|停产|断货|不支持|不合格|要求达到|满\s*\d|不能超|合格|[≤≥<>]"
)
_UNSAFE = re.compile(
    r"如果|假如|倘若|除非|或者|还要|还得|还需|同时|并且|且|此外|也要|而且|另外|还必须|"
    r"支持|符合.{1,6}才|只有.{0,14}才|必须能|要求能|并需|并要|才行|可以退|不限|不超过才|"
    r"不必|无需|不需要|不用满足|不要求|不一定|放宽到|放宽至|上次|之前|原来|改为|"
    r"查一下|查询|实时|上网|最新|附件|核实|大约|大概|左右|约为|约莫|估计|预计|"
    r"折算|换算|打折|汇率|优惠|含税|税费|运费|总和|合计|总共|(?<!预)算上|加上|平均|"
    r"还有|等选项|其他选项|其余候选|其他候选|另有|[「」“”‘’\"'≈～~±]"
)
_OPS = (
    (
        "≤",
        le,
        r"(?:不[能得要]?|禁止)(?:超过|高于|多于|大于|超出)|至多|最多|最高|上限|≤|<=",
    ),
    (
        "≥",
        ge,
        r"不[能得要]?(?:低于|少于|小于)|至少|最少|最低|下限|必须达到|要求达到|满|≥|>=",
    ),
    ("<", lt, r"低于|少于|小于|<"),
    (">", gt, r"高于|多于|大于|超过|>"),
)
_COMPARATOR = re.compile("|".join("(" + pattern + ")" for _, _, pattern in _OPS))
_VETO = re.compile(
    r"排除|别选|不要选|不能选|不能用|不选|不考虑|不接受|不要用|不可用|没货|缺货|售完|售罄|无货|断货|停产"
)


@dataclass(frozen=True, slots=True)
class Cell:
    field: str
    value: Decimal
    unit: str


def _labels(text: str) -> tuple[str, ...]:
    parts = tuple(_SEPARATOR.split(text.strip()))
    if not (2 <= len(parts) <= 8 and len(set(parts)) == len(parts)):
        return ()
    if re.search(
        r"(?:[两二三四五六七八\d]+[种个项款]|均可|都可以|可供|等等|其中|先选|之一|之中)",
        text,
    ):
        return ()
    if any(
        not re.fullmatch(r"[\w·][\w· +\-]{0,22}", n) or not signals.safe_label(n)
        for n in parts
    ):
        return ()
    return parts


def _name_list(line: str) -> tuple[str, ...]:
    markers = list(_LIST.finditer(line))
    if not markers:
        return ()
    strong = [m for m in markers if m[0] != "有"]
    marker = (strong or markers)[-1]
    if len(markers) > 1 and not strong and "的" not in line[: marker.start()]:
        return ()
    return _labels(line[marker.end() :])


def _result(names: tuple[str, ...], explanation: str) -> Analysis:
    winner = names[0] if len(names) == 1 else None
    conclusion = (
        f"唯一可行的原名为「{winner}」。"
        if winner
        else ("剩余多项可行，未确定唯一原名。" if names else "所列选项均不满足条件。")
    )
    return Analysis(
        True,
        winner,
        _CHECK + "本轮数据核对结果：" + explanation + "。" + conclusion,
        True,
    )


def _exclude(text: str) -> Analysis:
    chunks = [m[0].strip() for m in _CLAUSE.finditer(text)]
    if len(_VETO.findall(text)) != 1 or re.search(
        r"还|或是|都|不再|不排除|未|除非|必须|至少|上限|下限|预算|\d", text
    ):
        return _UNRESOLVED
    lists = [names for chunk in chunks if (names := _name_list(chunk))]
    if len(lists) != 1:
        return _UNRESOLVED
    names = lists[0]
    for chunk in chunks:
        for name in names:
            literal = re.escape(name)
            if re.fullmatch(
                rf"(?:这次|本次|请|先|我)?(?:排除|别选|不要选|不能选|不能用|不选|不考虑|不接受|不要用){literal}"
                rf"|{literal}(?:已|已经|现在)?(?:不可用|没货|缺货|售完|售罄|无货|断货|停产)(?:了)?",
                chunk,
            ):
                return _result(
                    tuple(n for n in names if n != name), f"原文已排除「{name}」"
                )
    return _UNRESOLVED


def _cell(s: str) -> Cell | None:
    m = _VALUE.fullmatch(s.strip())
    if not m or re.search(
        r"约|近|超过|不足|以上|以下|至少|最多|最低|估算|不含|起步", s
    ):
        return None
    field = re.sub(r"[为是：:]$", "", m["label"])
    return Cell(field, Decimal(m["num"]), m["unit"])


def _parse_rows(facts: str) -> dict[str, tuple[Cell, ...]]:
    """Decode repeated, same-schema records or explicitly aligned columns."""
    lines = [s.strip() for s in re.split(r"[。；;\n]+", facts) if s.strip()]
    if "分别" in facts:
        chunks = [m[0].strip() for m in _CLAUSE.finditer(facts)]
        lists = [names for s in chunks if "分别" not in s and (names := _name_list(s))]
        if len(lists) != 1:
            return {}
        names = lists[0]
        columns = []
        for s in chunks:
            if "分别" not in s:
                if not _name_list(s) and (_NUMBER.search(s) or _HARD.search(s)):
                    return {}
                continue
            label, values = s.split("分别", 1)
            values = re.sub(r"^[为是]", "", values)
            column = [_cell(v) for v in _SEPARATOR.split(values)]
            if len(column) != len(names) or not all(column):
                return {}
            if len({c.field for c in column}) > 1:
                return {}
            columns.append([Cell(label + c.field, c.value, c.unit) for c in column])
        return (
            dict(zip(names, zip(*columns, strict=True), strict=True)) if columns else {}
        )
    # Brackets must enclose the complete records. Drop no unmatched clauses.
    if lines and re.search(r"[（(]", lines[-1]):
        members = re.split(r"[）)]\s*(?:、|和|或|与|，|,)\s*", lines[-1])
        lines = lines[:-1] + [
            r.strip().rstrip("）)").replace("（", "，").replace("(", "，")
            for r in members
        ]
    rows = {}
    if len(lines) == 1 and re.search(
        r"[，,][^，,。]{1,18}的[^\d,，]{1,12}(?:为|是)", lines[0]
    ):
        lines = re.split(r"[，,](?=[^，,。]{1,18}的[^\d,，]{1,12}(?:为|是))", lines[0])
    for line in lines:
        if not _NUMBER.search(line):
            if rows or _name_list(line) or _HARD.search(line):
                return {}
            continue
        pair = re.split(r"[，,：:]|的", line, maxsplit=1)
        if len(pair) != 2:
            return {}
        name, record = pair
        name = name.strip()
        if (
            not re.fullmatch(r"[\w·][\w· +\-]{0,22}", name)
            or not signals.safe_label(name)
            or name in rows
        ):
            return {}
        cells = tuple(_cell(x) for x in re.split(r"[，,、]", record))
        if not all(cells):
            return {}
        rows[name] = cells
    return rows


def _condition(s: str):
    """Interpret a single numeric bound. Mixed signs or compound rules abstain."""
    if len(_NUMBER.findall(s)) != 1 or re.search(
        r"[-+−负]|未满|不满|刚满|不能达到|不能满足|或|并|范围|不止|不必", s
    ):
        return None
    num = _NUMBER.search(s)
    left, right = s[: num.start()].rstrip(), s[num.end() :].strip()
    ops = [_OPS[m.lastindex - 1][:2] for m in _COMPARATOR.finditer(left)]
    if re.search(r"以上$", right):
        right = right[:-2]
        ops.append(("≥", ge))
    elif suffix := re.search(r"以内|以下|内(?:结束|完成|到达)?$", right):
        right = right[: suffix.start()]
        ops.append(("≤", le))
    if left.endswith("只有") and right in ("元", "元钱"):
        right = "元"
        ops.append(("≤", le))
    if len(set(ops)) != 1:
        return None
    if right.endswith("的"):
        right = right[:-1]
    elif re.search(r"的\w{1,4}$", right):
        right = right.split("的", 1)[0]
    return (*ops[0], Decimal(num[0]), right)


def _aligned(field: str, rule: str) -> bool:
    """A lone column in the right unit need not be the requested attribute."""
    head = _NUMBER.split(rule, 1)[0]
    subject = _COMPARATOR.split(head, 1)[0]
    subject = re.sub(
        r"我|这[回次]|本次|必须|只能|要求|条件|请|绝|的|每.|本身|得|能|有|在|把",
        "",
        subject,
    )
    if not subject:
        return True
    if field and (subject in field or field in subject):
        return True
    if any(subject[k : k + 2] in field for k in range(len(subject) - 1)):
        return True
    # Only a general budget, never an arbitrary amount in the same currency.
    if re.search(r"预算|只有|最多出|费用|价格", rule):
        return bool(re.search(r"价|费|租金|预算", field))
    if subject in ("时间", "用时", "耗时", "时长"):
        return bool(re.search(r"时间|用时|耗时|时长", field))
    return False


def analyze(text: str) -> Analysis:
    """Bounded evidence for the host, independent of the user's learned choices."""
    if not text or len(text) > 2000 or not _HARD.search(text):
        return Analysis()
    if signals.private_or_unsafe(text) or _UNSAFE.search(text):
        return _UNRESOLVED
    if _VETO.search(text):
        return _exclude(text)
    limits = [
        (chunk, op)
        for chunk in _CLAUSE.finditer(text)
        if "分别" not in chunk[0] and (op := _condition(chunk[0]))
    ]
    if len(limits) != 1:
        return _UNRESOLVED
    chunk, (symbol, check, bound, unit) = limits[0]
    prefix = text[: chunk.start()].strip("。；;，, \n")
    prefix = re.sub(
        r"[。；;，,\n](?:我|这[次回])?(?:有|必须满足)?(?:一个|个)?(?:硬要求|条件|限制)$",
        "",
        prefix,
    ).strip("。；;，, \n")
    tail = text[chunk.end() :]
    if _NUMBER.search(tail) or re.search(
        r"还|并|必须|只要|不选|不能(?:选|用)|同时|一定要|最好|限制|除外|前提|另|需要|务必|不能是",
        tail,
    ):
        return _UNRESOLVED
    rows = _parse_rows(prefix)
    if not 2 <= len(rows) <= 8:
        return _UNRESOLVED
    schemas = {tuple((cell.field, cell.unit) for cell in row) for row in rows.values()}
    if len(schemas) != 1:
        return _UNRESOLVED
    schema = schemas.pop()
    if any(field and not signals.safe_label(field) for field, _ in schema):
        return _UNRESOLVED
    candidates = [
        i
        for i, (field, name) in enumerate(schema)
        if name == unit or (unit.startswith(name) and unit[len(name) :] in field)
    ]
    if len(candidates) > 1:
        candidates = [
            i for i in candidates if schema[i][0] and schema[i][0] in chunk[0]
        ]
    if len(candidates) != 1:
        return _UNRESOLVED
    i = candidates[0]
    explicit = unit[len(schema[i][1]) :]
    if not explicit and not _aligned(schema[i][0], chunk[0]):
        return _UNRESOLVED
    valid = tuple(name for name, row in rows.items() if check(row[i].value, bound))
    evidence = "、".join(
        f"「{name}」{row[i].value}{row[i].unit}" for name, row in rows.items()
    )
    return _result(valid, f"{schema[i][0]}{symbol}{bound}{schema[i][1]}，{evidence}")
