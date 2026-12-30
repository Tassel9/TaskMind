"""Recover a request label after a format-only re-display, never its prior answer."""

from __future__ import annotations

import hashlib
import json
import re

from . import signals
from .diagnostics import note

_LAYOUT = re.compile(r"逐行|分行|一行|每行|原序|顺序|原名|原样|格式|重列|重新列|再列")
_CHANGE = re.compile(
    r"换成|改用|取消|删除|另[外选]|增加|换掉|不同|逆序|排序|倒序|筛|只留|去掉(?!其他|其余)|重选|"
    r"不选|替我|推荐给|加上|补充|先选|价格|理由|比较|改为|下单|转给|历史"
)
_PICK = re.compile(r"^(?:好的?[，,。 ]*)?(?:那|就)?(?:我|选|要|决定|挑|还是|用|第)")
_CHOICE = re.compile(r"选|挑|定|要|用|第")
_RISK = re.compile(
    r"改成|改为|改用|换|删|停|忘|拒|别|不|这次|以后|下次|从此|重新|其实|记住|推荐"
)
_LIST = re.compile(r"列|展示|候选|选项|清单|逐行|挑|罗列|每项|给我看|给我选|让我选")
_START = re.compile(
    r"(?:候选项?|备选项?|选项)(?:分别是|有|包括|为|是|[：:])|可选(?:的是|为|是)?"
    r"|包括|有|[：:]|(?:我)?(?:在考虑|考虑|看中(?:了)?)|从"
)
_END = re.compile(
    r"(?:(?:都)?在考虑|都感兴趣|[中里]选|这[两二三四五六七八]个选项(?:先)?列给我|先列出来)$"
)
_SEP = re.compile(r"\s*(?:、|或者|和|与|或)\s*")
_TRANSCRIBE = re.compile(
    r"(?:请|麻烦)?(?:把|将)(?P<items>[^，。；！？,!?;\n]+?)"
    r"(?:都|全部|各自)?(?:分行|逐项|逐行)?(?:列出(?:来)?|列一下|列给我|写出(?:来)?|展示)"
    r"(?:吧|给我|给我看)?"
)
_MEMBER = re.compile(
    r"(?:另)?(?:一[个款项种条]|第[一二三四五六七八1-8][个款项种条]?)"
    r"(?:是|为|[：:])(?P<item>[\w·\- ]{1,32})"
)


def original_options(text: str) -> tuple[str, ...]:
    """Parse the complete source independently, without looking at the answer."""
    groups = []
    members = []
    for chunk in re.split(r"[，。；！？,!?;\n]", text):
        raw = chunk.strip()
        if member := _MEMBER.fullmatch(raw):
            item = member["item"]
            if _SEP.search(item):
                return ()
            members.append(item)
            continue
        if cmd := _TRANSCRIBE.fullmatch(raw):
            raw = cmd["items"]
        elif intro := _START.search(raw):
            raw = raw[intro.end() :].lstrip(" ：:")
        values = tuple(_SEP.split(_END.sub("", raw)))
        if len(values) < 2:
            continue
        if not all(re.fullmatch(r"[\w·\- ]{1,32}", v) for v in values):
            return ()
        groups.append(values)
    if members:
        if (
            groups
            or len(members) < 2
            or re.search(r"还有|除此|例如|举例|包括但|等等", text)
        ):
            return ()
        return tuple(members)
    return groups[0] if len(groups) == 1 else ()


def digest(cid: str, user: str, answer: str) -> str:
    return hashlib.sha256(
        json.dumps([cid, user, answer], ensure_ascii=False).encode()
    ).hexdigest()


def supports(display: str, reply: str, value: str) -> bool:
    """Only an exact visible name or an unambiguous position can support it."""
    names = display.strip().splitlines()
    if value not in names:
        return False
    ordinal = re.fullmatch(
        r"(?:我)?(?:就|还是)?(?:选|挑|要|用)?第([一二三四五六七八1-8])"
        r"[个项种款条]?[了吧。！! ]*",
        reply.strip(),
    )
    if ordinal:
        n = ordinal[1]
        index = int(n) - 1 if n.isdigit() else "一二三四五六七八".index(n)
        return index < len(names) and names[index] == value
    return bool(
        re.fullmatch(
            r"(?:我)?(?:就|还是|决定)?(?:选(?:择)?|挑|要|用|定)"
            + re.escape(value)
            + r"[了吧。！! ]*",
            reply.strip(),
        )
    )


def candidates(original: str, layout: str, display: str, reply: str) -> tuple[str, ...]:
    if (
        not _LAYOUT.search(layout)
        or len(layout) > 100
        or _CHANGE.search(layout)
        or not _LIST.search(original)
        or len(original) > 400
        or not _PICK.search(reply.strip())
        or not _CHOICE.search(reply)
        or len(reply) > 55
        or _RISK.search(reply)
        or any(
            signals.has_intent(s) or signals.private_or_unsafe(s)
            for s in (original, layout, display, reply)
        )
    ):
        return ()
    names = tuple(display.strip().splitlines())
    if not (
        2 <= len(names) <= 8 and len(set(names)) == len(names)
    ) or names != original_options(original):
        return ()
    start = 0
    for item in names:
        if (
            not signals.safe_label(item)
            or original.count(item) != 1
            or original.find(item, start) < 0
            or item in layout
        ):
            return ()
        start = original.index(item, start) + len(item)
    return names


async def source(
    store,
    chats,
    work,
    cid: str,
    first: tuple[str, str],
    last: tuple[str, str],
    reply: str,
) -> str:
    """Validate two immutable local receipts before restoring original task context."""
    if not work.parent or work.refs or not work.independent or work.decisions:
        return ""
    original, first_answer = first
    layout, display = last
    if not first_answer or not candidates(original, layout, display, reply):
        return ""
    parent = work.parent
    for request, answer in (last, first):
        if not parent:
            return ""
        sealed = await chats.preference_lineage(store.partition, parent)
        if not sealed:
            return ""
        data = store.open_lineage(sealed)
        if (
            data.get("result") != parent
            or data.get("task") != work.task
            or data.get("object_id") != work.object_id
            or data.get("binding") != digest(cid, request, answer)
            or not data.get("eligible")
            or not data.get("independent")
            or data.get("refs")
            or data.get("decisions")
        ):
            return ""
        parent = data.get("parent")
    if parent:
        return ""
    note("lineage", "verified_redisplay")
    return original
