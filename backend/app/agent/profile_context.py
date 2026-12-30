"""Desktop drafts carry field references. Only the local preview reads values."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from app.memory.profile import PROFILE_FIELDS
from app.models.types import Message, MessageRole

_ALIASES = {
    "姓名": "姓名|真实姓名|名字",
    "称呼": "称呼|昵称",
    "手机": "手机号码|手机号|联系电话|电话号码|电话|手机",
    "邮箱": "电子邮箱|电子邮件地址|邮箱地址|邮箱|邮件地址|e-?mail",
    "城市": "所在城市|常住城市|城市",
    "地址": "收件地址|收货地址|通讯地址|家庭住址|住址|地址",
    "邮编": "邮政编码|邮编",
    "单位": "工作单位|公司名称|公司|单位",
    "职业": "职业|职位",
    "学校": "学校|院校",
}
_FIELD = re.compile(
    "|".join(f"(?P<{key}>{aliases})" for key, aliases in _ALIASES.items()), re.I
)
_PERSONAL = re.compile(r"我的|本人的?|我自己|本机资料|我(?:登记|保存|留下)的")
_SHORT_LOOKUP = re.compile(
    r"(?:你还记得|你记得|请告诉我)?我叫什么(?:名字)?(?:吗)?[？?。]?"
)
_GROUPS = {
    "联系方式": ("手机", "邮箱"),
    "收件信息": ("姓名", "手机", "地址"),
    "收货信息": ("姓名", "手机", "地址"),
}
_INTENT = re.compile(
    r"填|草稿|起草|写一|写个|帮我写|代写|生成|整理|列出|带上|附上|"
    r"查一下|查查|显示|告诉我|还记得|是多少|是什么|叫什么|发给我看看|"
    r"列一下|做一份|加上|带入|写份|帮我拟|帮我起草|发我一下|给我看|给我一份"
)
_EXCLUDE = re.compile(
    r"不要|别用|不写|不填|不带|不用|无需|省略|去掉|删掉|移除|除外|不包含|不需要"
)
_OTHER = re.compile(r"(?:朋友|同事|客户|别人|家人|他|她|对方|孩子)的")

# A draft may mention an email or a document. Require an action or a concrete
# external source before routing a compound request back to ordinary tools.
_TOOL_WORK = re.compile(
    r"工作区|项目文件|代码库|仓库|数据库|目录下|表格[里中]|文件[里中]|附件中|"
    r"读取|读一下|打开|检索|搜索|搜一下|联网|上网|浏览|调用工具|"
    r"运行(?:脚本|命令|程序|测试)|执行(?:脚本|命令|程序|任务)|"
    r"写入|保存到|上传|提交到|发布到|发送给|转发给|发到|定时|提醒我|"
    r"收件箱|未读|查收|邮件(?:列表|标题|主题|内容|记录)|收(?:到|过)的?邮件|"
    r"\.(?:csv|xlsx?|json|md|txt|pdf|docx?|py|sql)(?![a-z0-9])",
    re.I,
)


def mixed_profile_task(text: str) -> bool:
    """External work cannot use local profile fields or inferred preferences."""
    return bool(
        _PERSONAL.search(text)
        and (_FIELD.search(text) or any(label in text for label in _GROUPS))
        and _TOOL_WORK.search(text)
    )


# The owner must govern the requested field or a list of fields. A topic
# elsewhere in the prompt may also happen to be a field name.
_TERM = "(?:" + "|".join((*_ALIASES.values(), *_GROUPS)) + ")"
_OWNED_FIELDS = re.compile(
    r"(?:(?:我的|本人的?|我自己的|我(?:登记|保存|留下)的)\s*"
    r"(?:(?:个人|本机)?资料(?:中|里)?的?)?|本机资料(?:中|里)?的?)\s*"
    rf"(?P<fields>{_TERM}(?:\s*(?:、|，|,|和|与|或|以及|及)\s*{_TERM})*)"
    r"(?=$|[\s，,。；;！!？?：:]|是多少|是什么|是哪|叫什么|"
    r"写|起草|拟|填|生成|整理|制作|做一|带上|列出|发给我|告诉我|显示|查一|加上)",
    re.I,
)


def requested_fields(text: str, *, v5: bool = False) -> tuple[str, ...]:
    """Recognize an explicit first-person lookup or text draft, not a topic."""
    if _SHORT_LOOKUP.fullmatch(text.strip()):
        return ("姓名",)
    if (
        not _PERSONAL.search(text)
        or not _INTENT.search(text)
        or mixed_profile_task(text)
    ):
        return ()
    if _OTHER.search(text) or re.search(
        r"假设|举例|例如|原文|引用|翻译|密码|验证码|身份证|银行卡|"
        r"发送给|直接发|提交到|发布到|写入文件|保存到|定时|提醒我|"
        r"手机(?:号段|壳|型号|系统|品牌|价格|坏|丢|屏幕|电池)|"
        r"邮箱(?:设置|登录|登不|收不到)|公司(?:的|地址|电话|邮箱|网站|业务)|"
        r"学校(?:的|地址|电话|邮箱|网站)|[「“\x22]|https?://",
        text,
    ):
        return ()
    wanted: set[str] = set()
    excluded: set[str] = set()
    for clause in re.split(r"[，,。；;！!？?\n]", text):
        target = excluded if _EXCLUDE.search(clause) else wanted
        for label, keys in _GROUPS.items():
            if "我的" + label in clause or "本人的" + label in clause:
                target.update(keys)
        for match in _FIELD.finditer(clause):
            key = match.lastgroup
            if key:
                target.add(key)
    if v5:
        owned = set()
        for reference in _OWNED_FIELDS.finditer(text):
            fields = reference["fields"]
            owned.update(m.lastgroup for m in _FIELD.finditer(fields))
            for label, keys in _GROUPS.items():
                if label in fields:
                    owned.update(keys)
        wanted.intersection_update(owned)
    return tuple(k for k in PROFILE_FIELDS if k in wanted and k not in excluded)


@dataclass(frozen=True)
class ProfileDraft:
    fields: tuple[str, ...]
    conversation_id: str
    requested: tuple[str, ...] | None = None

    def narrowed(self, text: str, changes: tuple[Message, ...]) -> ProfileDraft:
        """A steer can remove fields from a local draft, never authorize new ones."""
        allowed = set(self.fields).union(self._missing(text))
        for message in changes:
            change = message.content or ""
            if _TOOL_WORK.search(change) or _OTHER.search(change):
                allowed.clear()
                break
            for clause in re.split(r"[，,。；;！!？?\n]", change):
                named = {m.lastgroup for m in _FIELD.finditer(clause)}
                for label, keys in _GROUPS.items():
                    if label in clause:
                        named.update(keys)
                if _EXCLUDE.search(clause) or re.search(
                    r"撤销|撤回|取消|别再|别填|别写|隐藏|删除|不再", clause
                ):
                    allowed.difference_update(named)
                    if not named and re.search(
                        r"授权|资料|个人信息|占位符|全部|都|撤销|撤回", clause
                    ):
                        allowed.clear()
                elif named and re.search(r"(?:只|仅)(?:保留|留|填|用|写|要)", clause):
                    allowed.intersection_update(named)
        return ProfileDraft(
            tuple(key for key in self.fields if key in allowed),
            self.conversation_id,
            tuple(key for key in PROFILE_FIELDS if key in allowed),
        )

    def _missing(self, text: str) -> tuple[str, ...]:
        # Reuse the exact field set that admitted the draft, even when none
        # of those fields are saved locally.
        keys = self.requested if self.requested is not None else requested_fields(text)
        return tuple(k for k in keys if k not in self.fields)

    def marker(self, text: str) -> str:
        ids = "_".join(str(PROFILE_FIELDS.index(k)) for k in self.fields)
        missing = "_".join(str(PROFILE_FIELDS.index(k)) for k in self._missing(text))
        suffix = "_missing_" + missing if ids and missing else ""
        return "taskmind_profile_" + (ids or "none") + suffix

    def instruction(self, text: str) -> Message:
        tags = "、".join("{{" + k + "}}" for k in self.fields)
        missing = "、".join(self._missing(text))
        if tags:
            rule = (
                f"只输出用户需要的可直接使用的纯文本。必须原样使用这些占位符：{tags}。"
                "保留双层花括号。只允许上述占位符。不要添加注释、操作说明、"
                "存储状态、其他字段或补充资料的建议。"
            )
            if missing:
                rule += f"另有未设置的{missing}，请省略，桌面会单独提示。"
        elif missing:
            rule = (
                f"用户查询的{missing}尚未保存。请用一句话告知可去记忆页的个人资料补充。"
                "禁止生成任何花括号、占位符或猜测值。"
            )
        else:
            rule = "按最新要求给出纯文本。不得包含个人资料、花括号或占位符。"
        return Message(
            role=MessageRole.SYSTEM,
            name="taskmind_profile_draft",
            content=(
                "这是用户主动请求的个人资料查询或纯文本草稿。桌面端稍后在本机填值。"
                "只返回纯文本，禁止使用链接、代码块或工具。不要自行补全个人信息，"
                "不得复制历史资料或猜测。按当前要求直接起草，不重复询问已存字段。"
                + rule
            ),
        )


_active: ContextVar[ProfileDraft | None] = ContextVar("profile_draft", default=None)


@contextmanager
def profile_request(
    fields: tuple[str, ...],
    conversation_id: str,
    *,
    requested: tuple[str, ...] | None = None,
) -> Iterator[None]:
    selected = tuple(key for key in PROFILE_FIELDS if key in fields)
    token = _active.set(ProfileDraft(selected, conversation_id, requested))
    try:
        yield
    finally:
        _active.reset(token)


def current_profile(conversation_id: str | None) -> ProfileDraft | None:
    draft = _active.get()
    return draft if draft and draft.conversation_id == conversation_id else None
