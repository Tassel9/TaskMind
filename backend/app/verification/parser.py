"""识别直接、单目标的文件指令。只解析原始用户消息，不解析历史或模型文本。"""

from __future__ import annotations

import re

from .models import DeliveryRequirement

_REQUEST = re.compile(
    r"^\s*(?:(?:请|麻烦|帮我|please\b)\s*)*"
    r"(?:(?:在|于)(?:当前)?(?:工作区|项目)?(?:根目录|目录)?(?:下|中)?\s*)?"
    r"(?P<action>新建|创建|写入|生成|保存为|发布|create\b|write\b|publish\b)"
    # 描述词可连用，但整组须以空白或开引号分隔，保留“文件清单”“一个故事”。
    r"\s*(?:(?:一个|名为|文件|现有的?|已有的?|the\b|a\b|new\b|file\b|existing\b)+"
    r"""(?:\s+|(?=[`"“‘'])))*"""
    # 连写时只去掉一次明确的命名或限定短语。引号内始终是原名。
    r"(?:(?:(?:一个)?(?:文件)?名为|现有的|已有的)(?=\w))?"
    r"""(?P<quote>[`"“‘'])?(?P<path>[\w./\\-]+\.[a-zA-Z0-9]{1,12})[`"”’']?"""
    r"(?=$|[\s，,。；;（(：:]|\.$)",
    re.I,
)
_OTHER_FILE = re.compile(r"[\w./\\-]+\.[a-zA-Z][a-zA-Z0-9]{0,11}\b")
_JOINED_FILES = re.compile(r"\.[a-zA-Z][a-zA-Z0-9]{0,11}(?:和|与|或|以及)")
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
    r"(?:请\s*)?(?:无需|禁止|严禁|勿|别|不(?:要|必|需要?|用|得|能|可|准|允许)?)\s*"
    r"(?:(?:对外|自动|公开|直接|擅自|自行|立即|再)\s*)*发布|"
    r"\b(?:do not|don['’]t|without|no|never)\s+publish(?:ing)?\b",
    re.I,
)
_PUBLISH = re.compile(r"发布|\bpublish\b", re.I)
_CSV_TASK = re.compile(
    r"^(?:(?:请|麻烦|帮我)\s*)*(?:汇总|合计|统计|计算|求和)\s*"
    r"""["“‘']?[\w./\\-]+\.csv["”’']?(?=\s|的|，|,)"""
    r"(?P<instructions>[^。！？\n]{0,160}?)(?P<action>新建|创建|写入|生成|保存为)\s*"
    r"""["“‘']?(?P<path>[\w./\\-]+\.[a-zA-Z0-9]{1,12})["”’']?"""
    r"(?=$|[\s，,。；;（(：:]|\.$)",
    re.I,
)


def _private_prefix(text: str) -> tuple[str, bool]:
    """允许先说明不发布，再指定输出。前缀不能授予发布权限。"""
    prefix = _NO_PUBLISH.match(text)
    if not prefix:
        return text, False
    command = text[prefix.end() :].lstrip(" \t\r\n，,。；;")
    return re.sub(r"^(?:只|仅)(?:需|要)?\s*", "", command), True


def parse_csv_task(text: str) -> DeliveryRequirement | None:
    """识别复合指令中的单一输出。不从自然语言授予读取输入的权限。"""
    text = text.strip().replace("\x60", "")
    if _SKIP.search(text):
        return None
    text, private = _private_prefix(text)
    match = _CSV_TASK.match(text)
    if not match or re.search(r"不(?:要|必|用|需)?(?:新建|创建|写入|生成|保存)", text):
        return None
    tail = text[match.end() :]
    # 禁止发布可以写在操作前。授权仍只从输出路径后的指令判断。
    forbidden = (
        private or _NO_PUBLISH.search(match["instructions"]) or _NO_PUBLISH.search(tail)
    )
    # “sales.csv的金额列”中的“的”紧跟扩展名，不能依赖英文单词边界。
    files = re.sub(r"(?i)\.csv(?=的)", ".csv ", text) if forbidden else text
    if len(_OTHER_FILE.findall(files)) != 2:
        return None
    publish = not forbidden and bool(_PUBLISH.search(tail))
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
    command, private = _private_prefix(text.strip())
    request = _REQUEST.match(command)
    if not request:
        return parse_csv_task(text)
    # “甲.md和乙.txt”能整体匹配路径。整段加引号时才按单个原名处理。
    if not request["quote"] and _JOINED_FILES.search(request["path"]):
        return None
    tail = command[request.end() :]
    # 文件名和指定正文都是数据。正文中出现“发布”、问号或路径不改变要求。
    content = _EXACT.search(tail)
    rest = _EXACT.sub("", tail, count=1)
    if _SKIP.search(rest) or _OTHER_FILE.search(rest):
        return None
    action = request["action"].lower()
    publish_only = action in {"发布", "publish"}
    no_publish = private or _NO_PUBLISH.search(rest)
    rest = _NO_PUBLISH.sub("", rest)
    publish = not no_publish and (publish_only or bool(_PUBLISH.search(rest)))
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
