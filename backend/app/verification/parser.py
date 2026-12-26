"""识别直接、单目标的文件指令。只解析原始用户消息，不解析历史或模型文本。"""

from __future__ import annotations

import re

from .models import DeliveryRequirement

_REQUEST = re.compile(
    r"^\s*(?:(?:请|麻烦|帮我|please\b)\s*)*"
    r"(?:(?:在|于)(?:当前)?(?:工作区|项目)?(?:根目录|目录)?(?:下|中)?\s*)?"
    r"(?P<action>新建|创建|写入|生成|保存为|发布|create\b|write\b|publish\b)"
    r"\s*(?:(?:一个|名为|文件|现有的?|已有的?|the\b|a\b|new\b|file\b|existing\b)\s*)*"
    r"""[`"“‘']?(?P<path>[\w./\\-]+\.[a-zA-Z0-9]{1,12})[`"”’']?"""
    r"(?=$|[\s，,。；;（(：:]|\.$)",
    re.I,
)
_OTHER_FILE = re.compile(r"[\w./\\-]+\.[a-zA-Z][a-zA-Z0-9]{0,11}\b")
_EXACT = re.compile(
    r"(?:内容(?:必须)?(?:恰好?|严格|精确)?(?:为|是|等于|[:：])|"
    r"\b(?:containing|with (?:exact )?(?:content|text))(?: exactly)?)\s*"
    r"""(?:`([^`\r\n]*)`|"([^"\r\n]*)"|“([^”\r\n]*)”|'([^'\r\n]*)'|"""
    r"([a-zA-Z0-9_-]+)(?=$|[，。；,;（(]|\.$))",
    re.I,
)
_SKIP = re.compile(
    r"[?？]|(?:怎么|如何|有什么|是什么意思|举例|示例|请解释|演示|吗|教程|命令是什么)"
    r"|\b(?:example|tutorial|how to|instead|or)\b|或者|或是|如果|假设",
    re.I,
)
_NO_PUBLISH = re.compile(
    r"(?:无需|不要|不必|不需要|禁止|不)\s*发布|"
    r"\b(?:do not|don't|without|no)\s+publish(?:ing)?\b",
    re.I,
)
_PUBLISH = re.compile(r"发布|\bpublish\b", re.I)
_CSV_TASK = re.compile(
    r"^(?:(?:请|麻烦|帮我)\s*)*(?:汇总|合计|统计|计算|求和)\s*"
    r"""["“‘']?[\w./\\-]+\.csv["”’']?(?=\s|的|，|,)"""
    r"[^。！？\n]{0,160}?(?P<action>新建|创建|写入|生成|保存为)\s*"
    r"""["“‘']?(?P<path>[\w./\\-]+\.[a-zA-Z0-9]{1,12})["”’']?"""
    r"(?=$|[\s，,。；;（(：:]|\.$)",
    re.I,
)


def parse_csv_task(text: str) -> DeliveryRequirement | None:
    """识别复合指令中的单一输出。不从自然语言授予读取输入的权限。"""
    text = text.strip().replace("\x60", "")
    if _SKIP.search(text) or len(_OTHER_FILE.findall(text)) != 2:
        return None
    match = _CSV_TASK.match(text)
    if not match or re.search(r"不(?:要|必|用|需)?(?:新建|创建|写入|生成|保存)", text):
        return None
    tail = text[match.end():]
    forbidden = _NO_PUBLISH.search(tail)
    publish = bool(_PUBLISH.search(_NO_PUBLISH.sub("", tail)))
    if forbidden and publish:
        return None
    try:
        return DeliveryRequirement(
            path=match["path"],
            create=match["action"] in {"新建", "创建"},
            require_write=True,
            publish=True if publish else False if forbidden else None,
            content_uncertain=True,
        )
    except ValueError:
        return None


def parse_delivery_requirement(text: str) -> DeliveryRequirement | None:
    request = _REQUEST.match(text.strip())
    if not request:
        return parse_csv_task(text)
    tail = text.strip()[request.end() :]
    # 文件名和指定正文都是数据。正文中出现“发布”、问号或路径不改变要求。
    content = _EXACT.search(tail)
    rest = _EXACT.sub("", tail, count=1)
    if _SKIP.search(rest) or _OTHER_FILE.search(rest):
        return None
    action = request["action"].lower()
    publish_only = action in {"发布", "publish"}
    no_publish = _NO_PUBLISH.search(rest)
    rest = _NO_PUBLISH.sub("", rest)
    publish = publish_only or bool(_PUBLISH.search(rest))
    if publish and no_publish:
        return None
    exact = (
        next((s for s in content.groups() if s is not None), None) if content else None
    )
    # 拒绝把不受支持的内容说明悄悄降成“只要文件存在”。
    rest = re.sub(
        r"(?:不加换行|无换行|无末尾换行|no (?:trailing )?newline|"
        r"并|然后|再|将|该文件|文件|它|为交付物|发布|"
        r"\b(?:and|then|publish|it|as|an|artifact|the|file)\b|"
        r"[\s，。,.;；：:（）()])+",
        "",
        rest,
        flags=re.I,
    )
    try:
        return DeliveryRequirement(
            path=request["path"],
            create=action in {"创建", "新建", "create"},
            require_write=not publish_only,
            publish=True if publish else False if no_publish else None,
            exact_content=exact,
            content_uncertain=bool(rest),
        )
    except ValueError:
        return None
