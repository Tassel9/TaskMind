"""Host-side identity for an editable decision. No user text or preference values.

Latest-result authorization lives in conversation.preference_turns. A saved
parent can preserve the identity of a work, never authorize an ordinal reply.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import islice
from typing import TYPE_CHECKING
from uuid import uuid4

from .diagnostics import note

if TYPE_CHECKING:
    from app.conversation.store import SQLiteConversationStore
    from app.models.types import Message

    from .store import PreferenceStore

_parent: ContextVar[tuple[str, str] | None] = ContextVar("work_parent", default=None)


@contextmanager
def continue_work(conversation_id: str, parent_result_id: str) -> Iterator[None]:
    """Host binding for a selected work version, never from RPC parameters."""
    token = _parent.set((conversation_id, parent_result_id))
    try:
        yield
    finally:
        _parent.reset(token)


# Text can invalidate independence or mark a clear change of work, never supply IDs.
_RESUME = re.compile(
    r"(?:继续|接着|接上|沿用|上(?:回|次|一版)|之前|先前|原来|刚才|上一份|那[份版篇个]|旧稿)"
    r".{0,24}(?:稿|版|那|这|改|修|编|写|调整|润色|优化|做|处理|内容|文)"
    r"|(?:改|编辑|调整|润色|续写).{0,18}(?:上次|之前|上一|原稿|那[份版篇个])"
    r"|\b(?:continue|revise|edit|resume)\b.{0,30}\b(?:previous|earlier|last|that|same)\b",
    re.I,
)
_EDIT = re.compile(
    r"修改|改成|改为|改用|换成|挪到|移到|调到|润色|重写|重新生成|删掉|补充|重试|这[份篇段版]|原稿|上一版|同一"
)
_FRESH = re.compile(
    r"(?:另(?:外|起|做|写|拟|建)|新建|新增|新任务|再来|再写|另|下一)"
    r".{0,8}(?:[一两二新下][份篇个件张段封项本]|任务|独立|[份篇个件张])"
    r"|(?:帮我|请你|请|给我|^)(?:写|拟|起草|准备|生成|做|设计|规划)一份新的"
    r"|\b(?:new|another|separate)\b",
    re.I,
)
_EXPLICIT_FORM = re.compile(
    r"(?:请|必须|要求|先|使用|采用|用|以|按|保持|写成|指定|原样|限定)"
    r"(?P<value>[^，。！？；、\n]{1,18}?)(?:来写|记录|撰写|书写|编写|表示|呈现|输出|展示|格式|形式|为准|分隔|原样|结尾|开头|版本|写(?:出)?(?:[，。；！\n]|$))"
    r"|(?:明确指定|必须用|要求用|先用|请用|采用|使用|写成|改用|格式为|统一用)(?P<literal>[^，。！？；、\n]{1,16})(?:[，。！？；\n]|$)"
)
_USER_CORRECTION = re.compile(
    r"改[成用为选]|换[成用为]|还是用|不对|别用|纠正|偏好|停止学习|不再学习"
    r"|我选|就选|^就要|^(?:请)?(?:选|选择)?第\s*[一二三四五六七八九十0-9]+"
    r"|(?:这次|这回|本次|仅此一次|以后|今后).{0,10}(?:用|改|选|按|换)"
    r"|(?:忘记|忘掉|删除|停用|别再|不再).{0,18}(?:习惯|默认|喜好|选择)"
    r"|\b(?:switch to|change (?:that|it) to|i choose|i prefer)\b",
    re.I,
)
_PRESERVE = re.compile(
    r"(?:(?:除此之外|其余|其它|其他|别的|剩下的)(?:的|部分|内容|地方|项|方面|设置)*)?"
    r"(?:都|也|一律|全部|请|仍然|照旧|继续)*"
    r"(?:(?:保持|维持|保留)?(?:原样|现状|不变|不动|原状|原来的样子)"
    r"|(?:不要|不用|别|不)(?:再|做|作|进行)?(?:改|变|动|改动|更改|改变|修改|调整))"
    r"|(?:keep|leave)\s+(?:the rest|everything else|it)\s+(?:unchanged|as is)",
    re.I,
)
_DIRECTIVE = re.compile(
    r"(?:要求|必须|按|用|以|换成|改成|改为|写成|保留|选择|指定|采用)\s*"
    r"([^\s，。！？、；,.!?;]{1,40})"
)


def _tag(task: str, direction: str) -> str:
    return sha256((task + "\0" + direction).encode()).hexdigest()[:32]


def _instruction_tags(task: str, text: str) -> list[str]:
    # Record a small set of literal directives on their own source only.
    # An exact match can veto a new vote, never certify an opposite preference.
    tags = set()
    for match in islice(_DIRECTIVE.finditer(text), 8):
        phrase = match[1]
        for end in range(1, len(phrase) + 1):
            if (
                end == len(phrase)
                or phrase[end] in "的来去写做记表作画放为输出显示排呈"
            ):
                tags.add(_tag(task, phrase[:end]))
    return sorted(tags)


def feedback_intent(text: str) -> bool:
    """A veto on general memory writes. It cannot authorize evidence."""
    return bool(_USER_CORRECTION.search(text.strip()))


def fresh_goal(text: str) -> bool:
    return bool(
        _FRESH.search(text) and not (_EDIT.search(text) or _RESUME.search(text))
    )


def prior_instruction(previous: str, visible: str, value: str) -> str | None:
    """Conservative observation when the user had specified the prior direction.

    A format-only instruction unrelated to the value does not suffice. Never
    infer an opposite value from this check. Unknown semantics stay unknown.
    """
    if (
        value
        and value in previous
        and re.search(
            r"(?:要|按|以|使用|用|换成|改成|写成|保留|必须|选择|指定)\s*"
            + re.escape(value),
            previous,
        )
    ):
        return "instruction_repeated"
    for match in _EXPLICIT_FORM.finditer(previous):
        old = (match["value"] or match["literal"]).strip()
        if (
            old
            and old != value
            and (
                old in visible
                or match["literal"]
                or re.search(r"记录|为准|原样|表示|形式|格式|版本", match.group())
            )
        ):
            return "requested_revision"
    return None


@dataclass
class Work:
    task: str = field(default_factory=lambda: uuid4().hex)
    object_id: str = field(default_factory=lambda: uuid4().hex)
    parent: str = ""
    independent: bool = True
    origin: str = "new_work"
    refs: dict[str, int] = field(default_factory=dict)
    decisions: dict[str, int] = field(default_factory=dict)
    attempts: list[dict] = field(default_factory=list)
    handled: bool = False
    parent_attempt: int = 0
    directives: list[str] = field(default_factory=list)
    # Delivery is evidence about the assistant only. Never feed it to _apply.
    delivery: dict = field(default_factory=dict)
    prior_delivery: dict = field(default_factory=dict)
    prior_reminder: bool = False

    @classmethod
    async def begin(
        cls,
        store: PreferenceStore,
        chats: SQLiteConversationStore,
        cid: str,
        text: str,
        anchor: dict | None,
        *,
        source: tuple[str, str] | None = None,
    ) -> Work:
        link = _parent.get()
        explicit = bool(link and link[0] == cid)
        result = link[1] if explicit and link else anchor["result_id"] if anchor else ""
        if not result:
            if (
                _RESUME.search(text)
                or explicit
                or (
                    _EDIT.search(text)
                    and re.search(r"这[篇段份版]|原稿|原文|重试|重新生成", text)
                )
            ):
                note("lineage", "unknown_parent")
                return cls(independent=False, origin="unknown_parent")
            note("lineage", "new_work")
            return cls()
        if not explicit and fresh_goal(text):
            note("lineage", "new_work")
            return cls()
        protected = await chats.preference_lineage(store.partition, result)
        if not protected:
            note("lineage", "unverified_parent")
            return cls(independent=False, origin="unverified_parent", handled=True)
        data = store.open_lineage(protected)
        if source and anchor:
            from .redisplay import digest

            if data.get("binding") != digest(cid, *source):
                note("lineage", "source_mismatch")
                return cls(independent=False, origin="source_mismatch", handled=True)
        if (
            data.get("result") != result
            or not data.get("eligible")
            or (explicit and anchor and anchor["result_id"] != result)
        ):
            note("lineage", "invalid_parent")
            return cls(independent=False, origin="invalid_parent", handled=True)
        note("lineage", "verified_version" if explicit else "continuation")
        return cls(
            task=data["task"],
            object_id=data["object_id"],
            parent=result,
            independent=data["independent"],
            refs=data["refs"],
            decisions=data["decisions"],
            origin="continuation",
            parent_attempt=len(data["attempts"]),
            prior_delivery=data.get("delivery", {}),
            prior_reminder=data.get("origin") == "execution_reminder",
            handled=bool(feedback_intent(text) or _EDIT.search(text)),
        )

    def linked(self, anchor: dict | None) -> dict | None:
        if not anchor or not self.parent:
            return None
        return {
            **anchor,
            "influenced": int(bool(self.refs)),
            "usage_refs": json.dumps(self.refs) if self.refs else None,
        }

    def evidence(
        self, visible: str = "", options: Sequence[str] = (), selected: int = 0
    ) -> dict:
        data = dict(
            parent=self.parent,
            object_id=self.object_id,
            attempt=self.parent_attempt,
            origin=self.origin,
        )
        if options:
            # Only after grounding. Retain offsets into the verified parent
            # answer in display order, never copy its text into the ledger.
            offset = 0
            spans = []
            for option in options:
                start = visible.index(option, offset)
                offset = start + len(option)
                spans.append([start, offset])
            data["choice"] = dict(spans=spans, selected=selected)
        return data

    async def earlier_instruction(
        self,
        store: PreferenceStore,
        chats: SQLiteConversationStore,
        value: str,
        *,
        revising: bool,
    ) -> str | None:
        """Check source links even when replacing a registered decision."""
        source = self.parent
        tag = _tag(self.task, value)
        for _ in range(24):
            if not source:
                return None
            blob = await chats.preference_lineage(store.partition, source)
            if not blob:
                return "unverified_parent"
            data = store.open_lineage(blob)
            if data.get("result") != source or data.get("task") != self.task:
                return "unverified_parent"
            if not revising and tag in data.get("directives", ()):
                return "instruction_repeated"
            source = data["parent"]
        return "unverified_parent" if source else None

    def remember_requirements(self, text: str) -> None:
        self.directives = _instruction_tags(self.task, text)

    def observation(
        self,
        kind: str,
        target: dict | None,
        value: str,
        previous: str,
        visible: str,
        *,
        influenced: bool,
    ) -> str | None:
        if not self.independent or not self.parent:
            return "uncertain_independence"
        # A preservation clause supplies no reusable direction of its own.
        # Check the proposed value only: a specific edit can coexist with it.
        if kind == "correct" and _PRESERVE.fullmatch(value.strip(" \n\t，。！.!")):
            return "no_new_direction"
        if target and target["id"] in self.decisions:
            if self.decisions[target["id"]] != target["revision"]:
                return "stale_decision"
            if target["value"] == value:
                return "repeated_instruction"
            # Edits of a registered decision replace its single vote. Earlier
            # directions of this decision are no longer original constraints.
            return None
        if kind == "correct" and not influenced:
            return prior_instruction(previous, visible, value)
        return None

    def register(self, scope: str, attr: str, items: list[dict]) -> None:
        item = next(
            (
                r
                for r in items
                if (r["scope"], r["field"]) == (scope, attr)
                or {"scope": scope, "field": attr} in r.get("aliases", ())
            ),
            None,
        )
        if item:
            self.decisions[item["id"]] = item["revision"]
        note("attribution", self.origin)

    def separate_attribute(self, field: str, text: str, items: list[dict]) -> bool:
        """Only separate an explicitly named, disjoint correction.

        A missing or stale source cannot be resolved as a free decision.
        A choice from an influenced result remains ineligible.
        """
        if not field or field not in text:
            return False
        rows = [r for r in items if r["id"] in self.refs]
        return len(rows) == len(self.refs) and all(
            r["revision"] == self.refs[r["id"]]
            and r["value"] not in text
            and all(
                not set(field).intersection(label["field"])
                for label in (r, *r.get("aliases", ()))
            )
            for r in rows
        )

    def sent(self, messages: Sequence[Message], selected: list[dict]) -> None:
        provided = any(m.name == "taskmind_preference" for m in messages)
        refs = {r["id"]: r["revision"] for r in selected} if provided else {}
        self.attempts.append(dict(attempt=len(self.attempts) + 1, refs=refs))
        note("delivery", "adapter_request", hints=len(refs), attempt=len(self.attempts))

    def finish(self, run_id: str, eligible: bool, generated: bool) -> dict:
        # The blob and the messages commit together. The desktop does not yet
        # acknowledge display. Save neither chat content nor model reasoning.
        return dict(
            result=run_id,
            task=self.task,
            object_id=self.object_id,
            parent=self.parent,
            origin=self.origin,
            independent=self.independent,
            refs=self.refs,
            decisions=self.decisions,
            directives=self.directives,
            attempts=self.attempts,
            generated=generated,
            eligible=eligible,
            saved=True,
            displayed=None,
            **({"delivery": self.delivery} if self.delivery else {}),
        )
