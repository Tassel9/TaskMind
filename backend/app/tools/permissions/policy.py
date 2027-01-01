"""权限策略引擎：匹配已存规则，返回 ALLOW / ASK / DENY。

引擎只负责“规则匹配”，不负责与用户交互（那是 ApprovalGate 的事），
也不负责规则的创建（那是 rule_factory + store 的事）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

from app.sandbox.authorization import ExecutionInfo, digest

from .matchers import build_matcher
from .models import ApprovalScope, PermissionEffect, PermissionRule, PermissionVerdict
from .store import PermissionRuleStore


class PermissionPolicyEngine:
    """在给定作用域内查找与当前调用匹配的规则。"""

    def __init__(self, store: PermissionRuleStore) -> None:
        self._store = store

    async def evaluate(
        self,
        *,
        tool_name: str,
        arguments: dict,
        scope_ids: Sequence[str] | Mapping[ApprovalScope, str | None],
        execution_info: ExecutionInfo | None = None,
    ) -> PermissionVerdict:
        """评估一次工具调用；未命中任何规则时返回 ASK。"""

        matched_rules: list[PermissionRule] = []
        scoped = scope_ids if isinstance(scope_ids, Mapping) else None
        ids = scoped.values() if scoped is not None else scope_ids
        rules = await self._store.list(scope_ids=tuple(i for i in ids if i))
        for rule in rules:
            if rule.tool_name != tool_name:
                continue
            if scoped is not None and scoped.get(rule.scope) != rule.scope_id:
                continue
            if _matches(rule, arguments, execution_info):
                matched_rules.append(rule)
        if matched_rules:
            selected = max(matched_rules, key=_rule_priority)
            return PermissionVerdict(
                effect=selected.effect,
                rule_id=selected.id,
                rule=selected,
            )
        return PermissionVerdict(effect=PermissionEffect.ASK)

    @property
    def store(self) -> PermissionRuleStore:
        """返回策略使用的规则存储，供执行器校验依赖一致性。"""

        return self._store


def _matches(
    rule: PermissionRule, arguments: dict, execution_info: ExecutionInfo | None
) -> bool:
    if rule.matcher_type == "execution_signature":
        return (
            execution_info is not None
            and rule.matcher.get("signature") == execution_info.signature
            and execution_info.arguments_sha256 == digest(arguments)
        )
    if execution_info is not None and rule.effect is PermissionEffect.ALLOW:
        # Older rules knew nothing about the executable, input versions or grants.
        return False
    try:
        if rule.matcher_type == "http_arguments_sha256":
            return rule.tool_name == "http_request" and (
                rule.matcher["sha256"] == digest(arguments)
            )
        if rule.effect is PermissionEffect.DENY:
            # Legacy matchers are accepted exclusively for prohibitions.
            if rule.matcher_type == "command_prefix":
                return str(arguments.get("command", "")).startswith(
                    rule.matcher["prefix"]
                )
            if rule.matcher_type == "command_contains":
                return rule.matcher["contains"] in str(arguments.get("command", ""))
            if rule.matcher_type == "host_exact":
                host = urlsplit(arguments.get("url", "")).hostname
                return host == rule.matcher["host"].lower()
        return build_matcher(rule.matcher_type, rule.matcher).matches(arguments)
    except (KeyError, TypeError, ValueError, AttributeError):
        # An unreadable prohibition must not turn into permission.
        return rule.effect is PermissionEffect.DENY


def _rule_priority(rule: PermissionRule) -> tuple[int, int, float]:
    """规则冲突时优先 DENY，其次更具体的 Run，最后选择较新规则。"""

    effect_priority = {
        PermissionEffect.ALLOW: 1,
        PermissionEffect.ASK: 2,
        PermissionEffect.DENY: 3,
    }[rule.effect]
    scope_priority = 2 if rule.scope is ApprovalScope.RUN else 1
    return effect_priority, scope_priority, rule.created_at.timestamp()


__all__ = ["PermissionPolicyEngine"]
