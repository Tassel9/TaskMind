"""Local v5 control checks. No model calls or recommendation shortlists."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterator

Label = tuple[str, str]


def _compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _labels(row: dict) -> Iterator[Label]:
    for name in (row, *row.get("aliases", ())):
        if name.get("scope") and name.get("field"):
            yield name["scope"], name["field"]


# Only a complete instruction can authorize a destructive action. In
# particular, a word like "forget" inside a negation or quote isn't enough.
_FORGET = r"忘记|忘掉|删除|删掉|清除|forget|erase"
_STOP = (
    r"(?:停止|关闭|不要再|别再|不再|别|不)(?:自动)?(?:学习|学|记住|使用|采用|用)"
    r"|停用|停止|关闭|stop(?:learning|using)?"
)
_VERB = rf"(?:{_FORGET}|{_STOP})"
_COMMAND = re.compile(
    r"(?:以后|今后)?(?:请你?|麻烦你?|帮我|please)?(?:以后|今后)?"
    rf"(?:(?P<verb>{_VERB})(?P<post>.+)|(?:把|将)(?P<pre>.+?)(?P<end>{_VERB}))"
    r"[。.!]?"
)
_OWNER = re.compile(r"^(?:关于|有关)?(?:我在|我的|本人的?|我|my)?")
_MEMORY = re.compile(r"(?:偏好设置|偏好|习惯|记忆|preferences?|habits?)$")
_POINTING = re.compile(
    r"(?:刚才|刚刚|上次)?(?:用过|使用)?的?(?:这|那|该)(?:个|条|项)?|this|that"
)


def _names(subject: str, row: dict) -> bool:
    # Match the entire object, including any purpose the user specified.
    # A shared attribute or suffix cannot cancel a different explicit scope.
    for scope, field in _labels(row):
        scope = _compact(scope)
        for term in (field, row.get("value")):
            if not term:
                continue
            term = _compact(term)
            if term and subject.endswith(term):
                prefix = subject[: -len(term)]
                if not prefix or prefix in (scope, scope + "的", scope + "时的"):
                    return True
    return False


def control_target(
    text: str,
    target: dict,
    items: list[dict],
    anchor: dict | None,
    *,
    kind: str | None = None,
) -> bool:
    """Verify a uniquely named object or a single live, explicit reference."""
    if not target or target.get("state") == "disabled" or len(text) > 512:
        return False
    match = _COMMAND.fullmatch(_compact(text).rstrip(".!。"))
    if not match:
        return False
    verb = match["verb"] or match["end"]
    action = "forget" if re.fullmatch(_FORGET, verb) else "stop"
    if kind is not None and kind != action:
        return False
    obj = _OWNER.sub("", match["post"] or match["pre"], count=1)
    # Instructions to edit a document or to change this answer are not
    # persistent controls. Require a memory noun or an explicit memory verb.
    if not _MEMORY.search(obj) and not re.search(r"忘|学|forget|learning", verb):
        return False
    subject = _MEMORY.sub("", obj)
    if not subject:
        return False
    if _POINTING.fullmatch(subject):
        if not anchor or not _MEMORY.search(obj) or target not in items:
            return False
        try:
            refs = json.loads(anchor.get("usage_refs") or "{}")
        except (ValueError, TypeError):
            return False
        return bool(
            target.get("id")
            and type(target.get("revision")) is int
            and refs == {target["id"]: target["revision"]}
        )
    return [row for row in items if _names(subject, row)] == [target]


def _label(text: str) -> str:
    # Shared pronouns, verb particles and metadata suffixes carry too little
    # information to establish a related purpose or attribute.
    label = unicodedata.normalize("NFKC", text).casefold().strip()
    core = re.sub(r"^(?:我的|本人的?|个人的?|我自己的?)|(?:偏好|习惯)$", "", label)
    return re.sub(r"的|(?<=.)用(?=.)", "", core) or label


def _tokens(text: str) -> set[str]:
    # CJK labels need character-level comparison. Keep Latin words and
    # numbers intact so unrelated words sharing letters do not match.
    return set(re.findall(r"[a-z0-9]+|[^\W_]", text))


def _close(left: str, right: str) -> bool:
    """Lexical uncertainty veto. This never merges votes or assigns identity."""
    a, b = _label(left), _label(right)
    if not a or not b:
        return False
    if a == b:
        return True
    x, y = _tokens(a), _tokens(b)
    common = x & y
    if not common:
        return False
    # A short form or a spelling variation can share most of the shorter
    # label, even if the other label also contains qualifiers.
    if x <= y or y <= x:
        return True
    if len(common) >= 2:
        return 2 * len(common) >= min(len(x), len(y))
    return len(a) == len(b) == 2 and a[-1] == b[-1]


def blocked(scope: str, field: str, items: list[dict], *, using: bool = False) -> bool:
    """Check the full local partition, including aliases on either side.

    Stops veto learning and use. A manual pause vetoes use only. Follow
    recorded links exactly, never transitively expand an uncertain match.
    No preference values or controls need to leave the host.
    """
    controls = [
        row
        for row in items
        if row.get("state") == "disabled" or (using and row.get("auto_paused"))
    ]
    if not controls:
        return False
    query = (scope, field)
    names = {query}
    for row in items:
        if row.get("aliases"):
            known = set(_labels(row))
            if query in known:
                names.update(known)
    return any(
        _close(attr, f) and _close(purpose, s)
        for row in controls
        for s, f in _labels(row)
        for purpose, attr in names
    )
