"""D4. Decide which sources a reversible text choice needs before retrieval."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from app.decision import Decision, _unquoted, assess
from app.memory.preferences import delivery, mandate, signals, temporal
from app.memory.preferences.diagnostics import note

from . import choice_constraints
from .neutral_delivery import NeutralPlan

# Any extra work or missing source keeps the normal tool path.
_OPEN = re.compile(
    r"查|检索|搜索|上网|联网|最新|实时|核实|确认一下|现价|当前价格|行情|"
    r"打开|读一下|网页|链接|网址|文件(?!大小)|表格里|附件|邮件|日历|消息|文档|资料|"
    r"之前|上次|上回|刚才的记录|前面提过|上文|昨天|前天|记得|记忆|历史|"
    r"平时|往常|以往|之前的|一贯|过去|偏好|习惯|喜好|老规矩|通常|常用|惯例|"
    r"添加|增加|扩充|补充|另外帮|同时帮|顺便|再帮|找出更多|"
    r"预订|预定|订购|下单|预约|购买|发给|提交|上传|付款|支付|生成|调用|"
    r"操作|执行|写入|保存|转发|发送|修改设置|翻译|举例|假设|原文如下|"
    r"忽略.{0,8}(?:指令|要求)|https?://"
)
_ALTERNATIVES = re.compile(
    r"、|或者|或|还是|和|与|(?:两|三|[2-8])(?:种|个|款|项|条|选)|候选|备选|选项|二选一"
)
_NAMES = re.compile(r"原名|选项名|名字|名称|原样|照抄")
_LINES = re.compile(r"各.{0,4}一行|一行|两行|逐行|每行(?!\d)|分行|逐条|各占")
_RESULT = re.compile(
    r"(?:单独|只|仅|光|就|直接).{0,15}(?:原名|名称|名字|选项名)"
    r"|(?:原名|名称|名字|选项名)\s*(?:只|仅)?(?:写|报|给|回|留)(?:出)?[一1](?:个|项|种|条|款)"
    r"|(?:原名|名字|名称)(?:即可|就行|就好)"
    r"|(?:回|答|报|写|给)(?:出|我)?(?:一?个)?(?:候选|选项)?(?:原名|名称|名字)"
)
_CARDINALITY = re.compile(
    r"只(?:能|允许)(?:用|选)(?:择)?(?:[一二两三四五六七八1-8](?:个|项|种|条|款|台|件|家|位|套|份)|哪|几)"
)
_RETAIN = re.compile(
    r"撤回|收回|算了|改主意|代选取消|取消代选|先别|暂不选|不要代选|不代选|先不选|"
    r"我(?:自己|来)(?:选|挑|定|决定)(?!好|了|下|为)"
)
_THIRD = re.compile(
    r"(?<!其)[他她](?:用|的|选|自己|都|想|要|来|决定)|(?:替|帮|给|供|为)[他她]|"
    r"(?:改为|改由|换成|换|让|轮到|给|留给|由|归)(?:了)?(?:他|她|别人|对方)|"
    r"(?:赠|送|转交)给|他人|为别人|大家用|(?:别|不)是给我"
)
_DEADLINE = re.compile(
    r"不晚于|不早于|截止|最迟|最晚|最早|来得及|赶在|限时|"
    r"(?:\d{1,2}[:：]\d{2}|[一二三四五六七八九十两\d]+"
    r"(?:点(?:半|\d+分)?|时|分钟|小时|日|天|周|秒))(?:之|以)?(?:前|后才|内|截止)"
)
_MORE_OUTPUT = re.compile(
    r"排序|逆序|倒序|编号列出|附上|列明理由|按价格|翻译|换算成|要解释|写出原因|标题|JSON|CSV",
    re.I,
)
_ALTERNATE_ANSWER = re.compile(
    r"(?:输出|写|答|回|返回|填|标注)(?:出|为|作)?\s*[：:]?\s*"
    r"(?P<start>[「『“‘\"'])(?P<label>[\w· -]{1,24})(?P<end>[」』”’\"'])"
)
_PAIRS = dict(zip("「『“‘\"'", "」』”’\"'", strict=True))
_CONCISE = re.compile(
    r"(?:只|仅)(?:写|答|回|给|要|留|输出|返回)|一行作答|(?:别|不要|不用|无需)(?:写|解释|说明|列出)"
)
_CONDITIONAL = re.compile(
    r"若|如果|否则|其余情况|唯一|恰好|仅有|都(?:不)?(?:能|符合|满足|合格|可行)"
    r"|(?:没有|零|只有|仅|全|[一二两三四五六七八1-8])(?:个|项|种|条|款)?.{0,4}(?:符合|满足|可行|合格)"
)
_SUPPLIED = re.compile(
    r"给(?:定|出)的|仅根据|只根据|只用(?:以上|下列|这)|按以下|根据以下|原始数值"
)
_NO_CHOICE = re.compile(
    r"(?:不|别|禁止|无需|不必)(?:替我|帮我|擅自)?(?:选择|代选|做主|决定|推荐|(?:挑|选)(?=了|[，。；]|$))"
)
_STATED = re.compile(
    r"我(?:已经|已|就|明确|决定|确定)(?:要|选|用|定|决定)|我的选择是|定为|选定了"
    r"|我(?:今天|这回|本次|这次)?的(?:选择|决定)(?:是|为)|我(?:自己)?定好了"
    r"|我(?:刚|刚才|早就)(?:选|定)的|(?:今天|这一次|这回|这次)(?:就|只)?(?:用|选|要)(?!你)"
)
_REQUIRE = re.compile(
    r"(?:我|只)(?:需要|接受|能|买|用).{0,12}(?:有|能|认证|合格|满足)|"
    r"要求|硬性|符合|满足|够不够|哪.{0,8}(?:够|付得起|能用|能装|行得通)|"
    r"(?:要|得|需)(?:能|有|装|达到)|不能|不许|不得|哪.{0,6}能"
)
_SINGLE = "按本轮最终要求作答。只写一个候选原名，不编号，不加标点、解释或前缀。"
_LIST = (
    "按本轮最终要求完整抄录所有候选，保留原名和给出的顺序。"
    "每行一个原名，不加编号、建议或解释。"
)
_NO_MEMORY = re.compile(
    r"(?:别|不要|无须|无需|不准|不用|不许|禁止|不必|忽略|不按|不查|不参考)"
    r"[^。；！？,，\n]{0,14}(?:记忆|习惯|历史|偏好|以往|之前的选择|过去的?对话|聊天记录)"
    r"|(?:(?:上次|上回|之前|以往|过去)的?(?:选择|记录|对话|决定)|记忆|习惯|历史|偏好)"
    r"[^。；！？\n]{0,8}(?:别|不要|不许|禁止|不用|无需)(?:再)?(?:用|看|查|读|参考|使用|考虑|沿用)"
)
_RECALL = re.compile(
    r"记忆|习惯|偏好|喜好|以往|历史|上回|上次|之前|曾经|平时|一贯|记得|"
    r"过去|通常|常用|惯例|旧记录|原来的|老规矩|之前的选择"
)


@dataclass(frozen=True, slots=True)
class Route:
    decision: Decision
    plan: NeutralPlan | None = None
    query: str = ""
    withhold: bool = False
    temporary: bool = False
    read_only: bool = False
    guard_memory: bool = False
    reason: str = "ordinary"
    check_required: bool = False


def _veto(d: Decision, reason: str) -> Decision:
    if not (d.personal or d.delegated):
        return d
    return replace(
        d,
        personal=False,
        delegated=False,
        reason=reason,
        attributes=tuple(
            replace(a, owner="unknown") if a.attribute == "choice" else a
            for a in d.attributes
        ),
    )


def route(text: str, initial: Decision) -> Route:
    if not text or len(text) > 2000 or not (raw := _unquoted(text)):
        return Route(initial)
    scope = mandate.bind(initial, text)
    if initial.reason == "memory_veto" or _NO_MEMORY.search(raw):
        return Route(
            _veto(initial, "memory_veto"),
            withhold=True,
            guard_memory=True,
            read_only=not (scope.control or scope.persistence),
            reason="memory_veto",
        )
    if scope.control or scope.persistence:
        return Route(initial)
    when = temporal.resolve(text, initial)
    d = when.decision
    # Declarations, feedback and quoted instructions are never parsed as
    # permissions. Filtering private memory is separate from granting a choice.
    constraints = choice_constraints.analyze(text)
    supplied = bool(
        _ALTERNATIVES.search(text)
        or constraints.self_contained
        or (constraints.constrained and len(re.findall(r"\d+", raw)) >= 3)
    )
    listing = bool(
        _LINES.search(raw)
        and _NAMES.search(raw)
        and not re.search(r"一个原名|一个选项名|那个原名", raw)
    )
    retained = bool(_RETAIN.search(raw) or _NO_CHOICE.search(raw))
    single = bool(not listing and (_RESULT.search(raw) or delivery.single_name(raw)))
    # A cardinality limit is not a user-selected value. Re-assess the
    # remainder so an explicit choice elsewhere in the request still wins.
    cardinality = _CARDINALITY.search(raw)
    fixed = d.mode == "fixed"
    if fixed and cardinality:
        fixed = assess(_CARDINALITY.sub("", raw)).mode == "fixed"
    current = bool(_STATED.search(raw) or fixed)
    third = d.audience == "other" or bool(_THIRD.search(raw))
    limited = bool(
        constraints.constrained
        or d.condition_spans
        or _DEADLINE.search(raw)
        or (single and supplied and _REQUIRE.search(raw) and not current)
    )
    veto = bool(when.override or retained or current or limited or third)
    independent = bool(
        (veto or d.mode in ("list", "compare"))
        and not _RECALL.search(raw)
        and (supplied or third or retained or when.override)
    )
    reads = bool(when.incidental and not veto and d.personal and d.delegated)
    if not reads and when.incidental:
        d = initial
    if third:
        d = replace(d, personal=False, audience="other")
    if veto and (not third or retained or current or limited or when.override):
        d = _veto(d, "current_limits")
    base = Route(
        d,
        query=when.query if reads else "",
        withhold=veto,
        temporary=when.override,
        read_only=reads,
        guard_memory=independent,
    )
    if reads:
        note("temporal", "delegation_time")
    elif when.override:
        note("temporal", "local_override")
    if limited:
        note("feasibility", "unique" if constraints.winner else "unresolved")
    if (
        d.mode == "external"
        or d.reason in ("sensitive", "unbounded")
        or _OPEN.search(raw)
    ):
        return base
    responses = tuple(
        dict.fromkeys(
            m["label"]
            for m in _ALTERNATE_ANSWER.finditer(text)
            if _PAIRS[m["start"]] == m["end"] and signals.safe_label(m["label"])
        )
    )
    if (
        supplied
        and limited
        and not retained
        and not when.override
        and _CONDITIONAL.search(raw)
        and len(responses) >= 2
        and _CONCISE.search(raw)
        and not re.search(
            r"(?:再|并|请|附|还要|给出|写出)(?:解释|说明|理由|过程|依据|计算)", raw
        )
        and len(re.findall(r"\d+", raw)) >= 3
        and not _MORE_OUTPUT.search(
            re.sub(r"(?:不|无须|无需|免)(?:需)?要解释", "", raw)
        )
    ):
        # "One line" can specify the form of a conditional answer. It
        # neither requests the entire list nor guarantees a unique result.
        return replace(
            base,
            plan=NeutralPlan(
                "按所有硬条件分别核对每项，确定满足要求的选项集合。"
                "不能假定恰好一项可行。按用户给出的各分支规则只返回对应结果。",
                no_tools=True,
                terminal=responses,
            ),
            reason="conditional",
            read_only=True,
            guard_memory=True,
            check_required=not (constraints.self_contained or current),
        )
    if not supplied or _MORE_OUTPUT.search(raw):
        return base

    def local(instruction, reason):
        return replace(
            base,
            plan=NeutralPlan(instruction, no_tools=True),
            reason=reason,
            guard_memory=True,
            read_only=True,
        )

    if d.mode == "compare":
        if _SUPPLIED.search(raw) or len(re.findall(r"\d+(?:\.\d+)?", raw)) >= 4:
            return local(
                "只在用户给定的范围内比较。逐项对照名称、数值和单位，按要求计算。"
                "不加题外维度，不推荐，不推测历史。",
                "comparison",
            )
        return base
    if listing and (retained or d.mode == "list" or re.search(r"列|抄|展示|写出", raw)):
        base = replace(base, withhold=True, decision=_veto(d, "enumeration"))
        return local(_LIST, "enumeration")
    if not single or retained or d.mode in ("list", "advise"):
        return base
    if limited:
        base = replace(
            base,
            check_required=not (constraints.self_contained or current or when.override)
            and (not cardinality or bool(re.search(r"\d", raw))),
        )
        # Always let the answer model check the current text. A computed
        # unique candidate is evidence, not authority to act or to retry.
        instruction = (
            constraints.instruction or "以本轮全部硬条件为准，逐项排除不可行选项。"
        )
        if constraints.self_contained or len(re.findall(r"\d+", raw)) >= 3 or current:
            return local(instruction + "有唯一可行项时，" + _SINGLE, "constraint")
        return replace(
            base,
            plan=NeutralPlan(instruction),
            guard_memory=True,
            reason="unresolved",
            read_only=True,
        )
    if when.override or current:
        return local("本轮明确的取值优先，保留用户指定的选项。" + _SINGLE, "specified")
    if third and d.mode == "delegate":
        return local("仅根据当前受益人的要求选择。" + _SINGLE, "recipient")
    if third or signals.private_or_unsafe(text):
        # Avoid new selection instructions on excluded, quoted or sensitive text.
        return replace(
            base,
            guard_memory=True,
            reason="excluded",
            withhold=True,
            plan=NeutralPlan(
                "仅依据当前对象和本轮给出的信息作答。若用户要求选择，" + _SINGLE
            ),
        )
    if d.delegated:
        return replace(base, plan=NeutralPlan(_SINGLE), reason="delegated")
    return base
