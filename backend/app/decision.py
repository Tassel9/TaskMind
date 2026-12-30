"""Turn-local, value-blind interpretation of a text request.

This classifier sees only the latest user message. It can never authorize tools,
recover a previous delegation, or establish that a candidate is feasible.
Offsets refer to the input string. Keep the text out of the result and logs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Mode = Literal["list", "compare", "advise", "delegate", "fixed", "unknown", "external"]
Owner = Literal["agent", "user", "unknown"]


@dataclass(frozen=True, slots=True)
class AttributeDecision:
    attribute: Literal["choice", "presentation", "order", "action"]
    owner: Owner
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Decision:
    """A requested selection may have no free choice under the user's limits.

    Only 'delegated' represents discretion. 'personal' additionally requires
    a self beneficiary. Neither flag grants permission to take an action.
    """

    mode: Mode = "unknown"
    delegated: bool = False
    personal: bool = False
    reason: str = "no_mandate"
    neutral: bool = False
    attributes: tuple[AttributeDecision, ...] = ()
    audience: Literal["self", "other", "unknown"] = "unknown"
    audience_span: tuple[int, int] | None = None
    condition_spans: tuple[tuple[int, int], ...] = ()


# One clause may contain both an operation and a separate reservation, as
# in "list them for me to choose". Do not interpret an option noun as a verb.
_LIST = re.compile(
    r"列出|列(?:给|一列|一下|下|成|明|举|全|清|这|两|各|每|所有|选项|备选)|罗列"
    r"|逐[项行条]展示|逐行(?:写|给|输|列)|一行一个|每行一[个项]|每[个项]一行"
    r"|展示(?:一下|给我|所有|全部|这些|每|各|两|候选|备选|选项)"
    r"|(?:仅|只)(?:需|要)?(?:列|展示|呈现|照抄|抄写|转写)"
    r"|(?:候选|备选|选项).{0,12}(?:逐行|每[项个条]一行|一行一个|分行)"
    r"|(?:按|照)原(?:来|有)?顺序.{0,10}(?:写出|给出|输出|抄写|排列)"
    r"|(?:重新列|重列|再列|列个(?:候选)?清单)|(?:逐行|两行).{0,8}(?:原名|名字|名称)"
    r"|每(?:个)?(?:原名|名称|选项|名字)(?:各|单独|独占|占)?一行"
    r"|(?:一[个项种条]|每[个项种条])(?:单独|各)?占一行|(?:只|仅)(?:给|写|要|留)(?:出)?两行"
    r"|(?:清单|原名|名字|名称).{0,12}(?:两行|逐行|分行)|(?:给|列|留|整理).{0,8}清单"
    r"|每行(?:只)?(?:写|放|给|显示|抄|列|输出)(?:出)?一(?:个|项|条|种|款)"
    r"|(?:每(?:个|种|条|项)|各)(?:只)?(?:写|占|放|分|列)?一行|分行(?:抄|写|列|显示|输出)"
    r"|(?:原样|依次|逐行)(?:照)?(?:抄|列|输出|给出|写)|(?:写|抄|列)下(?:这|全部|所有|每)"
    r"|\b(?:list|enumerate|show all)\b",
    re.I,
)
_COMPARE = re.compile(
    r"对比|对照|比一比|比比|比较(?!便宜|贵|好|多|少|合适|适合|轻|重(?!量)|大(?!小)|小)"
    r"|优缺点|优劣|利弊|异同|有(?:什么|何|哪些)(?:区别|不同|差别)|差异|区别|不同点"
    r"|\b(?:compare|contrast|pros and cons|differences?)\b",
    re.I,
)
_ADVISE = re.compile(
    r"推荐|建议|你觉得|你更(?:看好|偏向|喜欢|倾向)|你(?:会|想|愿意)选"
    r"|(?:给我|供我|仅供|作(?:为)?|让我|留给我)参考|你(?:的)?看法|给.{0,3}意见"
    r"|你(?:会|更)?(?:选|挑)(?:择)?(?:哪|什么)|如果是你|你认为"
    r"|哪(?:一)?[款个项种样].{0,6}(?:更好|合适|适合|值得)|怎么选"
    r"|\b(?:recommend|suggest|advise|suggestions?)\b",
    re.I,
)
_DELEGATE = re.compile(
    r"(?:帮我|替我|给我|代我|请你|你来|请|由你|交给你|让你|替[他她]|为我)"
    r"(?:.{0,24}?(?<![候备可筛遴甄挑投竞精供])(?:挑(?!战)|选(?!项|择权|型|单|手|中的|择[，。！]?$)))"
    r"|(?:由你|交给你|听你|你(?:就|直接|自己|来)?|帮我|替我|给我|替[他她]|代我|为我|请你)"
    r"(?:来|直接|自行|最后|最终)?(?:拿(?:个)?主意|定(?!义|制|时|位)|决定|做主|作主|拍板|敲定|说了算"
    r"|做(?:个|出)?(?:(?:最后|最终)的?)?决定|挑(?!战)|选(?!项|手|择权))"
    r"|(?:直接|随便|从中|二选一|最终|请|里面|[里中])(?:挑|选)(?:出|其中)?一(?:[个种款项样]|$)"
    r"|(?:任选|任挑|代选|代挑)一[个种款项样]"
    r"|交给你(?:了|吧|$)|你看着办|(?:挑|选)(?:出|其中)?一[个种款项样]给我"
    r"|\b(?:pick|choose|decide|select) (?:for me|one|between|which)\b",
    re.I,
)
_FIXED = re.compile(
    r"(?:(?<![给替帮为代])我|本次|这次|最后|最终)(?:已经|已|就|还是|明确|最后|最终|决定)*"
    r"(?:选定|选了|定了|定为|选好|指定|选用|决定用|决定选)"
    r"|已(?:经)?(?:明确)?(?:选定|选好|决定|定为|指定)"
    r"|(?<![替给帮让由供为代诉])我(?:就|还是|最后|最终)?选(?!项|择权|哪|什么|一个|吧|了?再|[，。；！？\s]|$)"
    r"|我的(?:决定|选择)(?:是|为|已经)|我(?:已)?确定(?:要|用|选择|选|就)|(?:照|按|确认)我的(?:选择|决定)"
    r"|(?:就|还是|我想|这次|本次)(?:要|选|用|定为)(?!不|你|我|选项)"
    r"|只(?:能|允许)(?:选|用)|改(?:为|用|成)|换成"
    r"|(?:还是|我选)(?:第[一二三四五六七八\d]|前者|后者)"
    r"|\b(?:i (?:choose|chose|picked)|i've decided|already selected)\b",
    re.I,
)
_RESERVE = re.compile(
    r"(?:(?<![替给帮为代诉])我(?:自己|本人|再|来|自己来|自己再|亲自|会自己)?|(?<!你)自己|供我|由我|让我|等我)"
    r"(?:来|再)?(?:挑|定夺|决定|拍板|做主|选(?!项|型|定|好)|定[吧了。！]?)"
    r"|(?:选择权|决定权).{0,6}(?:我|保留)|(?:交给|留给)我(?:自己)?$"
    r"|我说了算|我再看|先不定|暂不决定|撤回|取消(?:刚才|之前|代选)|先别定"
    r"|(?:决定|选择|挑选|拍板)(?:由|归|在)我"
    r"|(?<![帮替为代])我(?:再|来|自己)?(?:做主|拿主意|作决定|做决定|定下来)"
    r"|\bi(?:'ll| will)? (?:decide|make the (?:final )?choice)\b",
    re.I,
)
_NEGATIVE = re.compile(
    r"(?:请勿|先别|别|不要|不用|无需|不能|不必|禁止|不想|不需要|不准|不许|不做|不作|不)"
    r"(?:替我|帮我|给我|再|任何|做|作|给出|给|你|让你|直接|擅自|代我|最后|最终|的|出|来){0,5}"
    r"(?:推荐|建议|决定|定夺|拍板|做主|挑|代选|选(?!项)|定(?!义)|下结论|下单|提交|购买|发送|操作)"
    r"|\b(?:do not|don't|no|without) (?:pick|decide|choose|recommend\w*|suggest\w*)\b",
    re.I,
)
_FORMAT = re.compile(
    r"排版|版式|格式|(?:显示|展示|呈现|输出|排版|排布)(?:形式|方式)|字体|字号|措辞|语气|布局"
)
_ORDER = re.compile(r"排列顺序|先后顺序|顺序|排序|次序|原序|排个序")
_FORMAT_DIRECTIVE = re.compile(
    r"自定|自行决定|随你|你来|由你|你定|交给你|你决定|你选|你安排|你做主|你拍板|你挑"
)
_ORDER_FIXED = re.compile(r"按|照|原|保持|不变|给出|依次")
_EXTERNAL = re.compile(
    r"下单|提交|支付|付款|购买|付钱|转账|预订|订购|预约|发给|发送|发布|执行|上传"
    r"|写入|保存到|删除|修改设置|代办|帮我订|给我订|订票|替我订"
    r"|标(?:记|注)(?:成|为)|执行操作|保存文件|代付|撤销(?:订单|预约)"
    r"|\b(?:buy|purchase|order it|book it|submit|publish|send|pay|delete)\b",
    re.I,
)
_UNSUITABLE = re.compile(
    r"贷款|投资|理财|用药|处方|治疗|手术|诊断|保险|法律|合同|密码|验证码|身份证|银行卡"
)
_MEMORY = re.compile(
    r"偏好|习惯|记得|记住|记忆(?:中|库|里|的|记录|[。，！]|$)|(?:查|读取|清除|关闭|我的)记忆"
    r"|上回|上次|平时我|我平时|以前|历史选择|往常|惯例"
    r"|喜欢什么|收藏夹|以后都|按我的(?:口味|偏好|情况|喜好)|我常用|老规矩|忘掉|停止学习"
    r"|\b(?:prefer\w*|remember|memory|history)\b",
    re.I,
)
_MEMORY_VETO = re.compile(
    r"(?:别|不|无需|不要|禁止|不用|不必|忽略|跳过)(?:再|用|遵循|考虑|参考|照|管|理会|沿用|按|依赖|采纳)*"
    r".{0,8}(?:偏好|习惯|历史|口味|喜好|常用|记忆|惯例|往常|以前|之前)"
)
_MORE = re.compile(
    r"联网|上网|搜索|查(?:询|找|看|一查|一下|资料|价格)|网页|打开|实时|最新|当前价格|行情"
    r"|库存|附件|文档|文件|资料库|调用|(?:使用|用上|借助)工具|补充|补全|再来|再加|再列|增添|扩充"
    r"|翻译|改写|绘制|生成图片|并写|顺便|同时帮|另外|再帮|然后帮|起草"
    r"|写一(?:篇|封|段|则|首|份|张|条|本|套|个)(?!选项|原名|名称|名字|候选|原文)"
    r"|(?:分析|总结|解释).{0,5}(?:原因|原因是|一下|理由)|https?://"
    r"|\b(?:search|check online|fetch|browse|latest|translate|add more)\b",
    re.I,
)
_PERSONAL = re.compile(
    r"我(?:个人|自己|本人|自用|家|在家|日常|的(?!习惯|建议|偏好|意见|要求|客户|同事|朋友))"
    r"|本人|自用|给自己|自己用|给我用|我用的|为自己|供我(?:本人)?使用"
    r"|自己(?:平时|日常)?(?:使用|穿|吃|喝)|我(?:平时|日常|每天).{0,8}用"
    r"|\b(?:my own|my personal|for myself)\b",
    re.I,
)
_OTHER = re.compile(
    r"(?:送|给|为|替|供|面向)(?:我的?)?(?:他|她|别人|同事|朋友|客户|家人|大家|来宾|我们|同学|对方|邻居|客人|用户|亲友)"
    r"|(?:给|替|为|供)我?(?:爸|妈|哥|姐|弟|妹|儿子|女儿|孩子|伴侣|爱人|妻子|丈夫|父母|长辈)"
    r"|使用者是|送人|礼物|赠品|礼品|公用|共用|团队|统一|公司|部门|集体|展览|展示样品|演示"
    r"|非自用|不(?:是|给|供)我|给人用|他人|代人|公众|公共|展台|橱窗|展厅"
    r"|(?:跟|与|和)我(?:本人|自己)?无关|(?:不考虑|别管|不用考虑)我"
    r"|[\u4e00-\u9fff]{2}(?<!自己)(?<!本人)(?<![我的])自用"
    r"|\b(?:for (?:someone|her|him|them)|gift|shared|team)\b",
    re.I,
)
_HARD = re.compile(
    r"排除|不(?:能|要|许|可|想|接受)(?:选|用|超过|高于|少于|含|考虑|低于)|别选|别用"
    r"|不选|禁用|只能|至少|最高|最低|最便宜|最短|最轻|最快|最省|不超过|以内|小于|大于"
    r"|优先|限制|前提|预算|必须|限定|售罄|停产|缺货|不可用|用不了|只剩|如果|除非|以.{1,12}为准"
    r"|只有|仅剩|只准|只可|仅限|没货|无货|无库存|已售完|卖完|断货|售完|不适用|不支持"
    r"|不允许|不接受|不考虑|不符合|不可选|无法|过敏|禁忌|不起|超标|超出|超时|过期|不合格"
    r"|(?:要求|需要|务必)(?:可|能|支持|符合|满足|带有|不含|低于|高于)|(?:只|仅)允许"
    r"|\b(?:unavailable|sold out|out of stock|must|cannot|can't|except|exclude|budget"
    r"|only if)\b",
    re.I,
)
_REPORTED = re.compile(
    r"以下(?:原文|文字|句子|指令|例子)|这(?:段|句)(?:话|请求|指令|需求)|"
    r"(?:对方|他|她|用户|朋友|别人|有人)(?:说|问|写|要求)|举例|例如|假设|转述|引用|翻译|示例"
    r"|(?:改成|改为|换成)(?:陈述|疑问|感叹|祈使|否定|肯定)句"
)
_WITHDRAW = re.compile(
    r"等一?等|等一下|先不|先别|算了|撤回|取消刚才|不急着|先只|暂时不|改主意|改口|先停|打住"
    r"|(?:只|仅)(?:要|需)?(?:列|展示|比较|对比|对照|原样|给我列)"
)
_REDELEGATE = re.compile(
    r"(?:现在|最终|最后|改成|改为|改由|还是|改主意).{0,10}(?:由你|交给你|你来|请你|替我|帮我)"
)
_CONTROL = re.compile(
    r"记住|忘记|忘掉|清除|停学|停止学习|不再学|别再学|关闭学习|停用|不再用|暂停|恢复学习"
    r"|从今|今后|往后|以后|长期|每次|下次|一律|恒定|总是|一直|通常|默认(?:选(?!项)|用|采用|改)"
    r"|\b(?:remember|forget|always|from now on|stop learning)\b",
    re.I,
)
_SPECIFY = re.compile(r"(?:按我说的|照我的选择|照我的要求)[，,]\s*(?:用|选|采用|写|定)")
_RETROSPECTIVE = re.compile(
    r"(?:本来|原本|原来|之前|开始|起初)(?:打算|想|准备|说)|(?:让|叫|要)我(?:来)?选"
)
_NO_LIMIT = re.compile(
    r"(?:没有|无|不限|不设)(?:任何|其他|额外)?(?:预算(?:限制)?|限制|前提|条件|要求)"
)
_CLAUSE = re.compile(r"[^，。；！？;,!?\n]+")
_BENEFICIARY = re.compile(r"(?:这|那)?(?:个)?是?(?:给|为)我自己选的")


def preference_conflicts(text: str, pattern: re.Pattern[str]) -> bool:
    """Check a confirmed delegation without treating its beneficiary as a veto."""
    return any(
        pattern.search(part[0]) and not _BENEFICIARY.fullmatch(part[0])
        for part in _CLAUSE.finditer(text)
    )


_QUOTES = {
    "“": "”",
    "「": "」",
    "『": "』",
    "‘": "’",
    '"': '"',
    "'": "'",
    "\x60": "\x60",
}


def _unquoted(text: str) -> str | None:
    """Mask quotes and code, preserving original offsets; reject unclosed quotes."""
    data = list(text)
    stack = []
    for i, ch in enumerate(text):
        if (
            ch == "'"
            and 0 < i < len(text) - 1
            and text[i - 1].isascii()
            and text[i - 1].isalnum()
            and text[i + 1].isalnum()
        ):
            continue
        if stack and ch == stack[-1]:
            stack.pop()
        elif ch in _QUOTES:
            stack.append(_QUOTES[ch])
        elif not stack:
            continue
        data[i] = " "
    return None if stack else "".join(data)


def assess(text: str) -> Decision:
    """Describe a request independently of preferences, retrieval and model output."""
    if not text or len(text) > 4096:
        return Decision(reason="unbounded")
    raw = _unquoted(text)
    if raw is None or _REPORTED.search(raw) or re.search(r"(?m)^\s*>", raw):
        return Decision(reason="quoted_or_reported")
    request = _NEGATIVE.sub(lambda m: " " * len(m[0]), raw)
    if m := _EXTERNAL.search(request):
        return Decision(
            "external",
            reason="external_action",
            attributes=(AttributeDecision("action", "unknown", *m.span()),),
        )
    if _UNSUITABLE.search(request):
        return Decision(reason="sensitive")
    details: list[AttributeDecision] = []
    operation: Mode = "unknown"
    choice: Mode = "unknown"
    reserved = False
    presentation = False
    advice = False
    last: tuple[int, int] | None = None
    # User-provided requirements about *what* to use own the value. A later
    # format instruction cannot delegate the value to the assistant.
    specified = _SPECIFY.search(request)
    for clause in _CLAUSE.finditer(request):
        s = clause[0]
        start = clause.start()
        before = raw[start : clause.end()]
        withdrawn = bool(_WITHDRAW.search(before))
        if withdrawn:
            choice = "unknown"
            reserved = True
            advice = False
            last = clause.span()
            if _LIST.search(s) or _COMPARE.search(s):
                operation = "unknown"
        if _COMPARE.search(s):
            operation = "compare"
        elif operation != "compare" and _LIST.search(s):
            operation = "list"
        if _ADVISE.search(s):
            advice = True
        if match := _ORDER.search(s):
            if _ORDER_FIXED.search(s[: match.start() + 1]):
                details.append(AttributeDecision("order", "user", *clause.span()))
        if (_FORMAT.search(s) or _ORDER.search(s)) and _FORMAT_DIRECTIVE.search(s):
            presentation = True
            details.append(
                AttributeDecision(
                    "presentation" if _FORMAT.search(s) else "order",
                    "agent",
                    *clause.span(),
                )
            )
            continue
        if _FIXED.search(s) or (specified and specified.start() == start):
            last = clause.span()
            choice = "fixed"
            reserved = False
            continue
        if _BENEFICIARY.fullmatch(s):
            # A beneficiary description says nothing about who now decides.
            continue
        if (
            (_RESERVE.search(s) and not _RETROSPECTIVE.search(s))
            or _NEGATIVE.search(before)
            or withdrawn
        ):
            reserved = True
            last = clause.span()
            if choice == "delegate":
                choice = "unknown"
            continue
        if (
            _DELEGATE.search(s)
            and (not reserved or _REDELEGATE.search(s))
            and choice != "fixed"
        ):
            last = clause.span()
            choice = "delegate"
            if _REDELEGATE.search(s):
                advice = reserved = False
    mode: Mode
    if choice == "fixed":
        mode, reason = "fixed", "current_selection"
    elif advice:
        mode, reason = "advise", "suggestion"
    elif choice == "delegate" and not reserved:
        mode, reason = "delegate", "explicit_delegation"
    elif operation != "unknown":
        mode, reason = operation, "preserve_user_choice"
    elif reserved:
        mode, reason = "unknown", "retained"
    else:
        mode, reason = "unknown", "no_mandate"
    more = bool(_MORE.search(request))
    control = bool(_CONTROL.search(request))
    restrictions = _NO_LIMIT.sub(lambda m: " " * len(m[0]), request)
    conditions = tuple(m.span() for m in _HARD.finditer(restrictions))
    # Being asked to resolve a constrained task is not evidence of a free
    # choice. The caller may answer using this turn's facts without a default.
    delegated = mode == "delegate" and not (conditions or more or control)
    if mode == "delegate" and not delegated:
        reason = "control" if control else "conditions_unverified"
    if mode != "unknown" or reserved:
        owner: Owner = "user"
        if mode == "delegate":
            owner = "agent" if delegated else "unknown"
        details.append(AttributeDecision("choice", owner, *(last or (0, len(text)))))
    neutral = mode in ("list", "compare") and not (
        (presentation and not reserved) or more or control or _MEMORY.search(request)
    )
    # These are cues in the user's own words, never evidence of feasibility.
    # Preserve them even when a more specific decision took precedence.
    other = _OTHER.search(request)
    audience = other or _PERSONAL.search(request)
    personal = False
    if delegated:
        if other or not audience:
            reason = "unconfirmed_beneficiary"
        elif _MEMORY_VETO.search(raw):
            reason = "memory_veto"
        else:
            personal = True
    return Decision(
        mode,
        delegated,
        personal,
        reason,
        neutral,
        tuple(details),
        audience="other" if other else "self" if audience else "unknown",
        audience_span=audience.span() if audience else None,
        condition_spans=conditions,
    )
