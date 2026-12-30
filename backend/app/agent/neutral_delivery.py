"""Current-turn output requirements for an already authorized neutral task.

This stage never decides *who* may choose. The caller must establish that the
user retained the decision. Only user text is consumed, never preference values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.memory.preferences import signals


@dataclass(frozen=True)
class NeutralPlan:
    instruction: str
    no_tools: bool = False
    literal: str | None = None
    choices: tuple[str, ...] = ()
    terminal: tuple[str, ...] = ()


_LIST = (
    "用户保留选择权。按用户给出的顺序，每个原选项名写一行。"
    "仅输出原名，不编号、不增删、不推荐、不解释。"
)
_DISPLAY = (
    "用户自行决定。按本轮指定的范围、顺序和格式完整列出选项，"
    "保留原名，不替用户选择、不推荐，不加无关说明。"
)
_COMPARE = (
    "用户自行决定。按指定维度逐项对照本轮给出的事实，保留各项原名、数值和单位。"
    "严格遵守用户的输出要求，只给比较结果。缺失信息不推测，不推荐、不代选。"
)
_OPEN_COMPARE = (
    "按用户指定的维度和格式中立比较，区分已知信息和未知项。不编造事实，不推荐、不代选。"
)

# Avoid applying neutral rendering to a compound task, or silently discarding
# requests for external evidence. In particular, an externally sourced list
# must not be treated as if the user's examples were exhaustive.
_MIXED = re.compile(
    r"下单|提交|发送|删除|写入|转账|购买|保存到|上传|执行|翻译|转述|引用"
    r"|顺便|再帮我|然后|另外|记住|我的(?:历史|习惯|偏好)|忽略.{0,8}(?:要求|指令)"
    r"|(?:帮我|替我|你来|由你|请你|给我)(?:直接)?(?:挑|选[一出个种哪]|决定|定一个|推荐)"
)
_LOOKUP = re.compile(
    r"查找|查询|查一下|搜索|搜一下|联网|检索|浏览|读取|实时|最新|今日|当前价格"
    r"|库存|资料库|附件|文档|网页|链接|上文|上一轮|再列|扩充|补充|更多|举例"
    r"|参考资料|引用来源|网上|哪家|文件|表中|图中|刚才|刚刚|市场|行情|实测|报告"
    r"|资料来源|公开资料|上网|查一查|官网|以往|历史|额外|其他选项|更多选项"
)
_LINES = re.compile(
    r"(?:每|一)(?:项|条|个|个选项|个名称|个原名|个选项名)一行|每行一(?:个|项|条)"
    r"|分行|逐行|一行一(?:个|项|条)|每行(?:只)?(?:列出|写|输出|放)一(?:个|项|条)"
)
_INTRO = re.compile(
    r"(?:候选项?|备选项?|可选项?|选项)(?:分别是|包括|为|是|有|[：:])"
    r"|可选(?!项|方案|方式|范围)|包括|有|[：:]"
)
_SEPARATOR = re.compile(r"\s*(?:、|或者|和|与|或)\s*")
_QUALIFIER = re.compile(
    r"请|帮我|给我|列出|只要|这几|这两|分别|之[中间]|等$|任选|可选|(?:候选|选项)"
    r"|推荐|解释|为例|共计|按照|其中|都行|不限|二选|三选|以及|改成|不要|一定"
    r"|或者是|作为|除了|附加|添加|换成|各自|提供|含有|优先|组合|选一个"
    r"|不选|排除|去掉|改用|留给|自选|我来|我选|我定|我要|供我|二者|两种|两项"
    r"|[一二两三四五六七八九十\d]+(?:款|项|种|个|件|组|条|类|套)$"
)

# A narrow allowlist for the instructions *outside* the original names.
# Unsupported tokens keep the model path. There is no fallback guessing a name.
_TRANSCRIPTION = re.compile(
    r"按(?:照)?(?:原有|原来|原|给定|给出|上述|输入|出现|提供)?的?(?:顺序|次序)"
    r"|顺序不变|保持原序|按原序|原样|逐字|照抄|不增删|不改变顺序"
    r"|(?:不(?:用|要|做|加|带|作)?|无需|别)(?:任何)?(?:推荐|解释|编号|序号|说明|建议)"
    r"|(?:供|由|留给|让)?我(?:自己|自行)?(?:来)?(?:挑选|选择|决定|选|挑)"
    r"|每(?:个|项|条)|(?:选项|候选项?)(?:名称|名)?|名称|原名|名字"
    r"|麻烦|请|给我|帮我|仅需|只需|只要|仅|只|全部|所有|这些|以上|以下|上述|如下|各"
    r"|列出|列举|列为|列成|列|写出|写|返回|输出|显示|展示|放|给出|保留|把|将|的"
    r"|[，。；！？,.!?;\s]"
)
_NAME = re.compile(r"原名|原样|逐字|名称|名字|选项名|候选名")
_FORMAT = re.compile(
    r"编号|序号|带上|加上|添加|用|以|表格|形式|输出为|格式|数组|列表|JSON|Markdown|CSV|[：:]",
    re.I,
)
_DATA = re.compile(
    r"(?:根据|基于|按照?|依据|仅用|只用).{0,8}(?:提供|给出|给定|以下|已知|现有|上述|本轮|所列)"
    r"|(?:数据|参数|条件|信息|事实)(?:如下|为|是|[：:])"
)
_BOUNDED = re.compile(
    r"(?:只|仅)(?:能|需|限)?(?:用|根据|按|基于|依据)"
    r"(?:我|本轮|刚才)?(?:这[些份组]|已给[出的]*|给出[的]*|给定[的]*|提供[的]*|以上|下列|以下)"
    r"(?:数据|数字|信息|事实|参数|条件|材料)"
)


def _enumeration(text: str) -> tuple[tuple[str, ...], str]:
    """Find one contiguous, explicitly supplied enumeration in this input."""
    found = []
    for clause in re.finditer(r"[^，。；！？,.!?;\n]+", text):
        match = _INTRO.search(clause[0])
        if not match:
            continue
        raw = clause[0][match.end() :].lstrip(" ：:").strip()
        separators = _SEPARATOR.findall(raw)
        if not separators:
            continue
        parts = tuple(_SEPARATOR.split(raw))
        if not (
            2 <= len(parts) <= 8
            and (len(separators) == 1 or all(s.strip() == "、" for s in separators))
            and len({p.casefold() for p in parts}) == len(parts)
            and all(
                re.fullmatch(r"[\w·][\w· +\-]{0,23}", x) and signals.safe_label(x)
                for x in parts
            )
            and not _QUALIFIER.search(raw)
            and not _LINES.search(raw)
        ):
            return (), ""
        found.append((clause, match, parts))
    if len(found) != 1:
        return (), ""
    clause, match, parts = found[0]
    prefix = text[: clause.start()] + clause[0][: match.start()]
    # A leading context/attribute can be removed only when descriptive. Keep
    # any leading output instructions in the contract check.
    if re.fullmatch(
        r"(?:我[\w ]{1,32}的[\w ]{1,16}[，,。])?[\w ]{0,16}", prefix
    ) and not re.search(
        r"请|要|按|帮|列|挑|选出|输出|只|给我|排序|逆序|倒序|写|把|将|每行|逐行|筛"
        r"|限|不|别|改|保留|删|除|优先|[一二两三四五六七八九十\d]+(?:种|个|项|条)",
        prefix,
    ):
        prefix = ""
    return parts, prefix + text[clause.end() :]


def plan(text: str, mode: str) -> NeutralPlan | None:
    """Build a content-free instruction and possibly an exact literal answer."""
    if mode not in ("list", "compare") or not text.strip() or len(text) > 2000:
        return None
    if _MIXED.search(text):
        return None
    if _LOOKUP.search(text):
        return NeutralPlan(_OPEN_COMPARE if mode == "compare" else _DISPLAY)
    if mode == "compare":
        # Numeric mentions can be stale context for a request for new facts.
        # Require an explicit restriction to supplied material to remove tools.
        bounded = bool(_BOUNDED.search(text))
        supplied = bounded or bool(_DATA.search(text))
        return NeutralPlan(_COMPARE if supplied else _OPEN_COMPARE, no_tools=bounded)

    choices, instructions = _enumeration(text)
    if not choices:
        return NeutralPlan(_DISPLAY)
    remainder = _TRANSCRIPTION.sub("", _LINES.sub("", instructions))
    exact = not remainder and _LINES.search(instructions) and _NAME.search(instructions)
    if exact and not signals.private_or_unsafe(text):
        return NeutralPlan(
            _LIST, no_tools=True, literal="\n".join(choices), choices=choices
        )
    return NeutralPlan(
        _DISPLAY, no_tools=not _FORMAT.sub("", remainder), choices=choices
    )


# In the closed path a model cannot repair an incorrect transcription. Check
# the whole contract, including instructions on either side of the names.
_EVIDENCE_NEEDED = re.compile(
    r"查|搜|最新|现价|今天|此刻|目前的|实际|官方|核实|出处|来源|预[测计]|公示"
    r"|上次|日历里|邮件|消息里|网上|资料|记录[里中]|数据库|现有的|再想|尽可能多|扩展|遗漏"
    r"|https?://|\b(?:latest|today|online|source|lookup|search|retrieve|real.time)\b",
    re.I,
)
_COMPOUND = re.compile(
    r"提交|下单|发送|转发|发给|发到|执行|操作|保存|上传|分享|记住|付款|转账"
    r"|删除|停止学习|清除|告诉他|另外|顺便|再帮我|翻译|解释一下|生成|忽略|复述"
    r"|习惯|偏好|以后|想要|替换|写入|改写|查看|调用|修改|附上"
)
_RETAIN = re.compile(
    r"(?:先|暂时)?(?:请勿|别|无需|不用|不要|不必|不做|不作|不加|不带|不需|不)"
    r"(?:再|给我|替我|帮我|任何|擅自|做|作|代我|直接|为我|给出){0,3}"
    r"(?:做决定|决定|代选|选择|选|挑选|挑|拍板|建议|推荐|分析|说明|解释|编号|序号|引号|评价|标点)"
    r"|(?:由|让|给|供|留给)?(?<![替帮])我(?:自己|自行|本人|亲自)?(?:再|来|最后)?"
    r"(?:做决定|决定|挑选|挑|选择|选(?!项)|定|拍板|做主|看)"
    r"|(?:选择权|决定权|决定|最后|选哪个|选什么|选哪款)(?:还是)?由我(?:自己)?(?:来做|来定|决定)?"
)
_CANCEL = re.compile(
    r"等等|等下|等一下|算了|改主意|撤回|反悔|先别|我再决定|我自己(?:选|挑|定|来)"
    r"|由我(?:来|决定)|决定权在我|不用(?:替|帮)我|还是我"
)
_CHOICE = re.compile(
    r"(?:请)?(?:替我|帮我|给我|你来|你帮我|由你|你|请)"
    r"(?:直接)?(?:做决定|决定|定|挑选|挑|选(?!项)|拍板|推荐)(?:一[个项种款]|吧)?"
)
_LINES_CLOSED = re.compile(
    r"(?:各|每(?:一)?(?:项|条|个|种|个选项|个名称|个原名|个选项名))"
    r"(?:各|都)?(?:独占|占|写|列|放|单独)?一行|每行(?:只)?(?:写|列出|列|放|给|输出)?"
    r"一(?:个|项|种|条|款)|一行一[个项条种款]|逐行|分行|一项一行|两行"
)
_MULTIPLE = re.compile(
    r"(?:每行|一行)(?:只|各)?(?:写|放|列|排|给|输出|显示)?[二两三四五六七八九十\d多几]"
)
_COPY = re.compile(
    r"(?:按|照|按照|保持|保留|沿用|依照)?(?:我|输入|给出|提供|出现|原本|原来|原有|原|给定|列出|上述|所给|当前)?"
    r"的?(?:先后|排列)?(?:顺序|次序|原序)(?:别变|不变|不动|别改|照旧)?"
    r"|(?:不要|别|不)(?:改变|改|变|打乱|调整)(?:顺序|原序|次序)"
    r"|一字不改|原样|逐字|照抄|不增删|只写|不多写|不附带|不评价哪款好"
    r"|(?:选项|候选项?|备选项?)(?:名称|名|原名)?|名称|名字|原名|各自|这几项"
    r"|(?:(?:这|那|所给的|给出的)?(?:[一二两三四五六七八1-8])(?:个|项|条|款|种))"
    r"|列出来|列一下|列出|列举|列为|列成|写出来|写出|返回|输出|显示|展示|给出|保留|写|列"
    r"|等等|等一下|等下|算了|现在|先|暂时|改成|改为|还是|请|帮我|给我|麻烦|只要|只需|仅需"
    r"|(?:去掉|不加|不要|不带|不用)(?:引号|标点|说明|分析|解释)|按我写的拼法"
    r"|全部|所有|这些|以上|以下|下面|上述|如下|各|它们|就好|即可|就行|把|将|仅|只|的|吧|但"
    r"|(?:格式|排版|版式)(?:交给你|你定|你决定|由你定)"
    r"|[，。；！？：:,.!?;\s]"
)
_COUNT = re.compile(r"([一二两三四五六七八九十\d]+)(?:个|款|项|条|种|行)")
_NUMBERS = dict(zip("一二两三四五六七八", (1, 2, 2, 3, 4, 5, 6, 7, 8), strict=True))
_FORBIDDEN_NAME = re.compile(
    r"^(?:[这那]些|如下|以下|有|是|为|这[两三]个)|(?:之一|两个|两者|都|之中|里面|吧|呢|即可|就好)$"
    r"|按顺序|选择|挑选|备选|限定|只用|只列|只有|不过|不含|不包括|分别|每项|任意|所有|附带"
)
# An unquoted final item may run directly into a quantity, availability or
# scope qualifier. Do not trim an inferred suffix or copy it as part of a name.
_UNCERTAIN_END = re.compile(
    r"(?<=[^\s一二两三四五六七八九十百千\d])\s*(?:这|共计?|总计|一共)?"
    r"[一二两三四五六七八九十百千\d]+\s*[\u4e00-\u9fff]"
    r"|(?:均|都|皆|全)(?:有|能|可|是|适|供|行|在|满足|符合)"
    r"|(?:有货|无货|缺货|售罄|可用|可供选择|可选用|可供挑选|可供比较|待定|供选择)$"
)


def _count_ok(instructions: str, size: int) -> bool:
    # Per-line cardinalities have been consumed separately.
    for match in _COUNT.finditer(instructions):
        num = match[1]
        if num != str(size) and _NUMBERS.get(num) != size:
            return False
    return True


def _closed_names(raw: str) -> tuple[str, ...]:
    """Split only an explicit contiguous enumeration, never a catalog or answer."""
    quoted = re.fullmatch(r"(?:[“「][^”」“「]{1,30}[”」][、和与或\s]*){2,8}", raw)
    if quoted:
        parts = tuple(re.findall(r"[“「]([^”」“「]+)[”」]", raw))
    else:
        if "、" in raw:
            parts = tuple(part.strip() for part in raw.split("、"))
            # A trailing conjunction can signal a mixed enumeration.
            if any(re.search(r"或者|或|与|和", x[:-1]) for x in parts):
                return ()
        else:
            parts = tuple(_SEPARATOR.split(raw))
        if len(parts) > 2 and "、" not in raw:
            return ()
        if any(_UNCERTAIN_END.search(name) for name in parts):
            return ()
    if not 2 <= len(parts) <= 8 or len({x.casefold() for x in parts}) != len(parts):
        return ()
    if (
        _QUALIFIER.search(raw)
        or _FORBIDDEN_NAME.search(raw)
        or _LINES_CLOSED.search(raw)
    ):
        return ()
    for name in parts:
        if not re.fullmatch(r"[\w·][\w· +&.#\-]{0,31}", name):
            return ()
        if not signals.safe_label(re.sub(r"[&.#]", "", name)):
            return ()
    return parts


def _source(text: str) -> tuple[tuple[str, ...], str]:
    found = []
    for clause in re.finditer(r"[^，。；！？,!?;\n]+", text):
        s = clause[0].strip()
        starts = list(
            re.finditer(
                r"(?:候选项?|备选项?|可选项?|选项)(?:分别是|包括|为|是|有|[：:])"
                r"|可选(?:的是|为|是)?|包括|有|[：:]|(?=^[“「])",
                s,
            )
        )
        if not starts:
            continue
        start = starts[-1].end()
        if len(starts) > 1 and starts[-1][0] == "有":
            continue
        raw = s[start:].lstrip(" ：:").strip()
        if not _SEPARATOR.search(raw) and "」「" not in raw:
            continue
        parts = _closed_names(raw)
        if not parts:
            continue
        found.append((clause, s[: starts[-1].start()], parts))
    if len(found) != 1:
        return (), ""
    clause, prefix, parts = found[0]
    prefix = text[: clause.start()] + prefix
    # Omit only an opening subject and a noun phrase identifying the field.
    # Descriptive context cannot consume a formatting/selection instruction.
    subject = re.match(
        r"^(?:请把|把)?(?:我[^，。！？；：:\n]{0,28}?的)?[\w ]{1,24}?"
        r"(?:[，,][\w ]{1,16}?)?(?=(?:按|照).{0,9}(?:顺序|次序|原序)|$)",
        prefix,
    )
    if subject and not re.search(
        r"不|只|要|去|别|按|照(?:着|抄)|保留|列(?!方式)|写(?:下|出)|给|改|每|挑|排除|限制|优先|倒序|反向|编号|序号|逆序|筛|附|表格|数组|"
        r"JSON|CSV|Markdown|输出|排序(?!方式)|任意|任选|推荐|选择|前[一二三四\d]|请(?!把)|[一二两三四五六七八九十\d]+(?:个|款|项|种|行)",
        subject[0],
        re.I,
    ):
        prefix = prefix[subject.end() :]
    return parts, prefix + text[clause.end() :]


def _copy_only(instructions: str, size: int) -> bool:
    # The caller already checked the decision, but a second operation (e.g.
    # "rank by score", "include a note") invalidates direct rendering.
    if not _LINES_CLOSED.search(instructions) or _MULTIPLE.search(instructions):
        return False
    instructions = re.sub(
        r"(?:格式|排版|版式)(?:交给你|你定|你决定|由你定)", "", instructions
    )
    # A standalone equality statement supplies no extra presentation work.
    # Keep qualifiers such as “若其他条件相同” and any attached conditions.
    rest = re.sub(
        r"(?:^|(?<=[，,。；;\n]))\s*(?:其余|其他)条件(?:都|均)?相同\s*(?=[，,。；;\n]|$)",
        "",
        instructions,
    )
    rest = re.sub(r"按这个顺序", "按原顺序", rest)
    rest = re.sub(r"每行只写(?=(?:选项名|原名|名称))", "每行写一个", rest)
    rest = rest.replace("分两行", "两行")
    rest = _RETAIN.sub("", rest)
    if (
        _CANCEL.search(instructions)
        and (first := _CHOICE.search(instructions))
        and _CANCEL.search(instructions, first.end())
    ):
        rest = _RETAIN.sub(
            "", instructions[: first.start()] + instructions[first.end() :]
        )
    if _CHOICE.search(rest) or re.search(
        r"推荐|建议|排名|逆序|重排|倒序|去重|排序|筛选", rest
    ):
        return False
    if "两行" in rest and size != 2:
        return False
    rest = _LINES_CLOSED.sub("", rest)
    if not _count_ok(rest, size):
        return False
    return not _COPY.sub("", rest)


_METRIC = re.compile(r"\d+(?:\.\d+)?")
_SHOW_VALUES = re.compile(
    r"原(?:数值|数据|数字)|各自数据|保留.{0,16}(?:数值|数字|数据|单位)|"
    r"具体(?:数值|数字|数据)|原价|逐项写|写全|标明|列明|并列|分行|两行|分别列"
)
_EXTRA_WORK = re.compile(
    r"差(?:额|距|值|多少)|相差|优缺点|优劣|优点|分析|解释|理由|评价|"
    r"哪(?:款|项|个|种|只)|性价比|更[多少大小高低]|最佳|最适|再加|再列|推荐|建议|"
    r"换算|折算|排序|表格|列对比|优先|平均|折扣|计算|总计|比率|变化|百分比|JSON|CSV|Markdown",
    re.I,
)


def _compare_closed(text: str, choices: tuple[str, ...]) -> NeutralPlan:
    """Require parallel supplied records, never infer missing or current facts."""
    open_task = NeutralPlan(_OPEN_COMPARE)
    request = re.sub(
        r"(?:别|不(?:用|要)?|无需)(?:评价|判断|决定)(?:哪[个款项种])?(?:更)?(?:好|合适|适合)?",
        "",
        text,
    )
    if _EXTRA_WORK.search(_RETAIN.sub("", request)):
        return open_task
    if not choices or not (_SHOW_VALUES.search(text) or _BOUNDED.search(text)):
        return open_task
    labels = sorted(choices, key=len, reverse=True)
    rows = set()
    shapes = set()
    for fragment in re.split(r"[，。；！？,!?;\n]", text):
        line = fragment.strip()
        name = next((label for label in labels if line.startswith(label)), None)
        if name is None:
            continue
        body = line[len(name) :]
        if len(_METRIC.findall(body)) < 2:
            continue
        if (
            name in rows
            or len(body) > 80
            or any(label in body for label in labels)
            or _CHOICE.search(body)
            or re.search(r"帮我|请|对比|比较|要求|按照|记住|这次|先别", body)
        ):
            return open_task
        shapes.add(_METRIC.sub("#", body))
        rows.add(name)
    if len(rows) != len(choices) or len(shapes) != 1:
        return open_task
    # Parallel rows do not prove the requested fields are present or that
    # no calculation is needed. All comparisons stay on the model path.
    return NeutralPlan(_COMPARE, no_tools=True, choices=choices)


def plan_closed(text: str, mode: str) -> NeutralPlan | None:
    """D3 only. The caller first verifies a neutral, manual text request."""
    if (
        mode not in ("list", "compare")
        or not text.strip()
        or signals.private_or_unsafe(text)
    ):
        return None
    if _COMPOUND.search(text) or signals.has_intent(text):
        return None
    if _LOOKUP.search(text) or _EVIDENCE_NEEDED.search(text):
        return NeutralPlan(_OPEN_COMPARE if mode == "compare" else _DISPLAY)
    choices, instructions = _source(text)
    if mode == "compare":
        return _compare_closed(text, choices)
    if choices and _copy_only(instructions, len(choices)):
        return NeutralPlan(
            _LIST, no_tools=True, literal="\n".join(choices), choices=choices
        )
    return NeutralPlan(_LIST if _name_request(text) else _DISPLAY)


_DECORATION = re.compile(r"^(?:[-+•]|(?:[（(]?\d+[.、)）]))\s*")
_OTHER_OUTPUT = re.compile(
    r"标题|开头|开场|引导|前缀|后缀|首行|末行|结尾|加上|注明|署名|副题|加粗|"
    r"代码|表格|排序|倒序|反向|逆序|去重|筛选|解释|理由|说明|补充|新增|扩展|引号|序号|编号|"
    r"格式化|括号|大写|小写|拼音|翻译|冒号|逗号|符号|标点|字母序|从[高低大小]|"
    r"第[一二三四五六七八\d]|前[一二三四五六七八\d]|[Jj][Ss][Oo][Nn]|CSV|Markdown"
)


def _name_request(text: str) -> bool:
    """Constrain model formatting without supplying any candidate or removing tools."""
    return bool(
        _LINES_CLOSED.search(text)
        and _NAME.search(text)
        and not _MULTIPLE.search(text)
        and not _OTHER_OUTPUT.search(_RETAIN.sub("", text))
        and not re.search(
            r"更多|举例|扩充|增添|补全|挑出|选出|前几|一部分|排除|不要列", text
        )
    )


def verified_names(text: str, task: NeutralPlan) -> tuple[str, ...]:
    """Require a complete user-supplied list before checking draft decorations."""
    if task.literal or not _name_request(text):
        return ()
    if _EVIDENCE_NEEDED.search(text) or _LOOKUP.search(text) or _COMPOUND.search(text):
        return ()
    names, outside = _source(text)
    if not names or not _count_ok(_LINES_CLOSED.sub("", outside), len(names)):
        return ()
    if _OTHER_OUTPUT.search(_RETAIN.sub("", outside)):
        return ()
    if any(text.count(x) != 1 for x in names):
        return ()
    return names


def terminal_answer(answer: str, allowed: tuple[str, ...]) -> str | None:
    """Keep only an unambiguous last line in a closed conditional answer."""
    if not allowed or len(answer) > 2000 or not answer.strip():
        return None
    lines = answer.strip().splitlines()
    last = lines[-1].strip()
    value = last[2:-2] if last.startswith("**") and last.endswith("**") else last
    if value not in allowed or answer.strip() == value:
        return None
    if len(lines) > 1:
        previous = "\n".join(lines[:-1]).strip()
        if not previous or re.search(
            r"(?:不选|排除|错误|不应|放弃|不能选|不要|不可|反例)[：:。]?$", previous
        ):
            return None
        if any(line.strip().strip("*") in allowed for line in lines[:-1]):
            return None
        if lines[-2].strip() and not re.search(
            r"(?:答案|结论|回复|返回|结果).{0,8}[：:]$", previous
        ):
            return None
    return value


def plain_name(answer: str, names: tuple[str, ...]) -> str | None:
    """Never convert a reason, negation or ambiguity into a choice."""
    if not names or len(answer) > 100:
        return None
    for item in names:
        if not answer.count(item) == 1 or any(x in answer for x in names if x != item):
            continue
        if answer.strip() == item:
            return None
        value = re.escape(item)
        if re.fullmatch(
            r"\s*(?:(?:选|选择|答案|选中项)(?:是|为|[：:])?\s*)?"
            rf"(?:{value}|\*\*{value}\*\*|「{value}」|“{value}”)[。.]?\s*",
            answer,
        ):
            return item
    return None


def undecorate(answer: str, names: tuple[str, ...]) -> str | None:
    """Strip a preface/numbering only. Never repair a missing, new or reordered item."""
    if not names or len(answer) > 2000 or any(answer.count(x) != 1 for x in names):
        return None
    lines = [line.strip() for line in answer.strip().splitlines() if line.strip()]
    if len(lines) == len(names) + 1:
        if len(lines[0]) > 65 or not lines[0].endswith(("：", ":")):
            return None
        if re.search(r"建议|推荐|已选|选择了|我选|首选|帮你决定|执行|提交", lines[0]):
            return None
        lines = lines[1:]
    if len(lines) != len(names):
        return None
    for line, name in zip(lines, names, strict=True):
        item = _DECORATION.sub("", line)
        if item not in (name, f"**{name}**"):
            return None
    raw = "\n".join(names)
    return raw if raw != answer.strip() else None
