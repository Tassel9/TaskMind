"""不可绕过的工具权限控制 Hook。

负责把权限档位、策略引擎匹配结果与人工审批门组合成最终决定：
- FORBIDDEN → 直接拒绝；
- HUMAN_APPROVAL → 先查策略引擎（规则命中则放行，规则拒绝则拒绝），
  否则交给人审批门；用户选择 RUN/CONVERSATION 时创建并保存规则。
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass

from app.models.types import ToolPermission
from app.sandbox.authorization import ExecutionInfo

from .approval import (
    ApprovalDecision,
    ApprovalGate,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalScope,
)
from .desktop_access import full_control
from .hooks import ToolExecutionContext, ToolHook, ToolHookDecision
from .permissions.models import PermissionEffect, PermissionRule
from .permissions.policy import PermissionPolicyEngine
from .permissions.rule_factory import build_safe_rule
from .permissions.store import PermissionRuleStore

RuleFactory = Callable[..., PermissionRule]


@dataclass(frozen=True, slots=True)
class _ApprovalOutcome:
    """人工审批响应及其创建的可记忆规则。"""

    response: ApprovalResponse
    rule: PermissionRule | None = None


def _scope_ids(context: ToolExecutionContext) -> dict[ApprovalScope, str | None]:
    """规则评估涉及的作用域：Run 和当前会话。"""

    return {
        ApprovalScope.RUN: context.run_id,
        ApprovalScope.CONVERSATION: context.conversation_id,
    }


class PermissionHook(ToolHook):
    """根据工具权限档位决定是否允许继续执行。"""

    critical = True

    def __init__(
        self,
        approval_gate: ApprovalGate,
        *,
        policy: PermissionPolicyEngine | None = None,
        rule_store: PermissionRuleStore | None = None,
        rule_factory: RuleFactory = build_safe_rule,
    ) -> None:
        self._approval_gate = approval_gate
        self._policy = policy
        self._rule_store = rule_store
        self._rule_factory = rule_factory

    async def before_execute(
        self,
        context: ToolExecutionContext,
    ) -> ToolHookDecision | None:
        definition = context.tool_definition
        if definition is None:
            return None

        permission = definition.permission
        if permission is ToolPermission.FORBIDDEN:
            return ToolHookDecision(
                denied_reason=(
                    f"Tool '{context.tool_call.name}' is forbidden "
                    "for model execution."
                )
            )
        execution = context.metadata.get("execution_info")
        if permission is not ToolPermission.HUMAN_APPROVAL and execution is None:
            return None

        request = ApprovalRequest(
            tool_call_id=context.tool_call.id,
            tool_name=context.tool_call.name,
            arguments=(
                deepcopy(context.arguments)
                if execution or context.tool_call.name == "http_request"
                else context.arguments
            ) or {},
            description=context.metadata.get("image_target", definition.description),
            run_id=context.run_id,
            conversation_id=context.conversation_id,
            ui_scope=definition.ui_scope.value,
            execution_info=execution,
        )

        if self._policy is not None:
            verdict = await self._policy.evaluate(
                tool_name=context.tool_call.name,
                arguments=context.arguments or {},
                scope_ids=_scope_ids(context),
                execution_info=execution,
            )
            if verdict.effect is PermissionEffect.DENY:
                return ToolHookDecision(
                    denied_reason=(
                        f"Tool '{context.tool_call.name}' execution was denied "
                        "by a stored permission rule."
                    )
                )
            if verdict.rule_id and verdict.effect is PermissionEffect.ASK:
                return ToolHookDecision(approval_request=request)
            if (
                request.reusable
                and verdict.effect is PermissionEffect.ALLOW
                and verdict.rule_id
            ):
                return ToolHookDecision(
                    approval_request=request,
                    matched_rule=verdict.rule,
                )
        if full_control():
            context.metadata["desktop_grant"] = True
            return None

        if permission is ToolPermission.ALLOWED:
            return None
        return ToolHookDecision(approval_request=request)

    async def permits_dispatch(
        self,
        context: ToolExecutionContext,
        arguments: dict,
        execution_info: ExecutionInfo | None,
        *,
        approved_by_user: bool,
    ) -> bool:
        """A prohibition or a revoked grant can arrive while approval is pending."""
        if self._policy is None:
            return True
        verdict = await self._policy.evaluate(
            tool_name=context.tool_call.name,
            arguments=arguments,
            scope_ids=_scope_ids(context),
            execution_info=execution_info,
        )
        if verdict.effect is PermissionEffect.DENY:
            return False
        if (
            not verdict.rule_id and context.metadata.get("desktop_grant")
            and full_control()
        ):
            return True
        if approved_by_user or verdict.effect is PermissionEffect.ALLOW:
            return True
        return (
            verdict.rule_id is None
            and context.tool_definition is not None
            and context.tool_definition.permission is ToolPermission.ALLOWED
        )

    async def request_approval(
        self,
        request: ApprovalRequest,
        *,
        context: ToolExecutionContext | None = None,
    ) -> _ApprovalOutcome:
        """把审批请求交给审批门；选择临时或会话范围时保存规则。"""

        response = await self._approval_gate.request_approval(request)
        if (
            response.decision is ApprovalDecision.APPROVED
            and request.reusable
            and response.scope in (ApprovalScope.RUN, ApprovalScope.CONVERSATION)
            and context is not None
        ):
            rule = await self._create_rule(request, response.scope, context)
            if rule is not None:
                return _ApprovalOutcome(response=response, rule=rule)
        return _ApprovalOutcome(response=response)

    async def _create_rule(
        self,
        request: ApprovalRequest,
        scope: ApprovalScope,
        context: ToolExecutionContext,
    ) -> PermissionRule | None:
        if self._rule_store is None:
            return None
        scope_id = _scope_ids(context).get(scope)
        if not scope_id:
            return None
        rule = self._rule_factory(
            tool_name=request.tool_name,
            arguments=request.arguments,
            scope=scope,
            scope_id=scope_id,
            **(
                {"execution_info": request.execution_info}
                if request.execution_info is not None
                else {}
            ),
        )
        await self._rule_store.add(rule)
        return rule

    async def clear_run_rules(self, run_id: str) -> int:
        """Run 结束时清理其临时审批规则。"""

        if self._rule_store is None:
            return 0
        return await self._rule_store.remove_scope(ApprovalScope.RUN, run_id)

    @staticmethod
    def denied_reason(
        context: ToolExecutionContext,
        decision: ApprovalDecision,
    ) -> str | None:
        """审批未通过时返回拒绝原因。"""

        if decision is ApprovalDecision.APPROVED:
            return None
        return (
            f"Tool '{context.tool_call.name}' execution was denied "
            "(requires human approval)."
        )


__all__ = ["PermissionHook"]
