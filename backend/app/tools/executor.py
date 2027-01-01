"""本地工具的安全执行边界。

包含三道防线：
- 权限控制：ALLOWED 直接执行；HUMAN_APPROVAL 需人工审核；FORBIDDEN 拒绝。
- 资源限制：超时、输出截断、参数必须是 JSON 对象。
- 生命周期 Hook：权限、事件和可观测性通过统一执行阶段接入。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import replace
from time import perf_counter
from typing import Any

from app.models.types import ToolCall, ToolPermission, ToolResult
from app.run_scope import ensure_active
from app.sandbox.authorization import ExecutionInfo, digest, dispatch_scope

from .approval import ApprovalDecision, ApprovalGate, DenyAllGate
from .base import BaseTool, ToolNotApplied
from .builtin.http_request import HttpRequestTool
from .desktop_access import full_control
from .hooks import ToolExecutionContext, ToolHook, ToolHookDecision, ToolHookRunner
from .observability import (
    InMemoryExecutionLogger,
    ObservabilityHook,
    ToolExecutionLogger,
    ToolExecutionRecord,
    _now_iso,
)
from .output import ToolOutputRecorder
from .permission_hook import PermissionHook
from .permissions.models import PermissionEffect
from .permissions.policy import PermissionPolicyEngine
from .permissions.rule_factory import build_safe_rule
from .permissions.store import PermissionRuleStore
from .recovery import prepare_dispatch
from .registry import ToolRegistry

MAX_TOOL_OUTPUT_CHARS = 20_000


class ToolExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        *,
        timeout_seconds: float | None = None,
        max_output_chars: int = MAX_TOOL_OUTPUT_CHARS,
        approval_gate: ApprovalGate | None = None,
        logger: ToolExecutionLogger | None = None,
        hooks: Sequence[ToolHook] = (),
        policy_engine: PermissionPolicyEngine | None = None,
        rule_store: PermissionRuleStore | None = None,
        rule_factory: Any = build_safe_rule,
        output_recorder: ToolOutputRecorder | None = None,
    ) -> None:
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero")
        if max_output_chars <= 0:
            raise ValueError("max_output_chars must be greater than zero")
        if max_output_chars > MAX_TOOL_OUTPUT_CHARS:
            raise ValueError(f"max_output_chars cannot exceed {MAX_TOOL_OUTPUT_CHARS}")
        if (
            policy_engine is not None
            and rule_store is not None
            and policy_engine.store is not rule_store
        ):
            raise ValueError("policy_engine and rule_store must use the same store")
        resolved_store = rule_store or (
            policy_engine.store if policy_engine is not None else None
        )
        resolved_policy = policy_engine or (
            PermissionPolicyEngine(resolved_store)
            if resolved_store is not None
            else None
        )
        self._registry = registry
        self._rule_store = resolved_store
        self._timeout_seconds = timeout_seconds
        self._max_output_chars = max_output_chars
        self.logger = logger or InMemoryExecutionLogger()
        self._permission_hook = PermissionHook(
            approval_gate or DenyAllGate(),
            policy=resolved_policy,
            rule_store=resolved_store,
            rule_factory=rule_factory,
        )
        self._hooks = (
            self._permission_hook,
            ObservabilityHook(self.logger),
            *hooks,
        )
        self._output_recorder = output_recorder

    @property
    def execution_records(self) -> tuple[ToolExecutionRecord, ...]:
        """最近的执行记录（仅当使用 InMemoryExecutionLogger 时可用）。"""
        if isinstance(self.logger, InMemoryExecutionLogger):
            return self.logger.records
        return ()

    async def clear_run_rules(self, run_id: str) -> int:
        """清理一次 Agent Run 创建的临时审批规则。"""

        return await self._permission_hook.clear_run_rules(run_id)

    async def can_route_shell_read(
        self, run_id: str, conversation_id: str | None
    ) -> bool:
        """Keep original dispatch for scoped Shell restrictions, even signatures."""
        if self._rule_store is None:
            return True
        ids = (run_id, conversation_id) if conversation_id else (run_id,)
        rules = await self._rule_store.list(scope_ids=ids)
        return not any(
            rule.tool_name == "run_shell_command"
            and rule.effect is not PermissionEffect.ALLOW
            for rule in rules
        )

    async def execute(
        self,
        tool_call: ToolCall,
        *,
        context: ToolExecutionContext | None = None,
        hooks: Sequence[ToolHook] = (),
    ) -> ToolResult:
        ensure_active()
        started_at = perf_counter()
        started_iso = _now_iso()

        tool = self._lookup_tool(tool_call)
        if isinstance(tool, HttpRequestTool):
            # Keep the original request distinct from any observer's copy.
            tool_call = tool_call.model_copy(deep=True)
        arguments = _safe_arguments(tool_call.arguments)
        http_digest = None
        if isinstance(tool, HttpRequestTool):
            try:
                http_digest = digest(arguments)
            except (TypeError, ValueError):
                return self._failure(tool_call, "Invalid HTTP arguments", started_at)
        base_context = context or ToolExecutionContext(tool_call=tool_call)
        definition = tool.definition if tool is not None else None
        if definition and hasattr(tool, "execution_info"):
            definition = definition.model_copy(deep=True)
        execution_context = replace(
            base_context,
            tool_call=tool_call,
            tool_definition=definition,
            arguments=arguments,
            metadata={
                **base_context.metadata,
                "started_at": started_iso,
                "execution_info": None,
                "desktop_grant": False,
            },
        )
        hook_runner = ToolHookRunner(*self._hooks, *hooks)
        if (
            isinstance(tool, HttpRequestTool) and tool.image_reader
            and arguments and arguments.get("extract_images") is True
        ):
            provider, model = tool.image_reader.target()
            execution_context.metadata["image_target"] = f"{provider} / {model}"
        execution = None
        if definition and definition.permission is not ToolPermission.FORBIDDEN:
            try:
                execution = await _execution_info(tool, arguments)
            except Exception as exc:
                result = self._failure(
                    tool_call,
                    f"Cannot verify execution before approval: {type(exc).__name__}",
                    started_at,
                )
                return await self._complete(execution_context, result, hook_runner)
            execution_context.metadata["execution_info"] = execution
        permission_check = await hook_runner.before_execute(execution_context)

        if tool is None:
            result = self._failure(
                tool_call,
                f"Tool not found: {tool_call.name}",
                started_at,
            )
            return await self._complete(execution_context, result, hook_runner)

        ensure_active()
        denied_reason = await self._authorize(
            execution_context,
            hook_runner,
            permission_check,
        )
        if denied_reason is not None:
            result = self._failure(tool_call, denied_reason, started_at)
            return await self._complete(execution_context, result, hook_runner)

        ensure_active()
        result = await self._dispatch(
            tool,
            tool_call,
            execution_context,
            started_at,
            execution,
            http_digest=http_digest,
            approved_by_user=(
                permission_check is not None
                and permission_check.approval_request is not None
                and permission_check.matched_rule is None
            ),
        )
        metadata = execution_context.metadata
        if metadata.get("operation_acquired") and (
            result.success or metadata.get("operation_no_effect")
        ):
            await metadata["operation_store"].resolve_operation(
                metadata["operation_id"], result
            )
        ensure_active()
        return await self._complete(execution_context, result, hook_runner)

    def _lookup_tool(self, tool_call: ToolCall) -> BaseTool | None:
        try:
            return self._registry.get(tool_call.name)
        except KeyError:
            return None

    async def _authorize(
        self,
        context: ToolExecutionContext,
        hook_runner: ToolHookRunner,
        check: ToolHookDecision | None,
    ) -> str | None:
        """返回被拒绝的原因；允许执行时返回 None。"""
        try:
            if check is None:
                return None
            if check.denied_reason is not None:
                return check.denied_reason
            if check.approval_request is None:
                return None

            request = check.approval_request

            # 规则命中：无需询问用户，直接放行并记录命中事实。
            if check.matched_rule is not None:
                await hook_runner.on_approval_completed(
                    context,
                    request,
                    ApprovalDecision.APPROVED,
                    rule=check.matched_rule,
                )
                return None

            await hook_runner.on_approval_required(context, request)
            outcome = await self._permission_hook.request_approval(
                request,
                context=context,
            )
            await hook_runner.on_approval_completed(
                context,
                request,
                outcome.response.decision,
                rule=outcome.rule,
            )
            return self._permission_hook.denied_reason(
                context,
                outcome.response.decision,
            )
        except Exception as exc:
            return f"Permission check failed: {type(exc).__name__}: {exc}"

    async def _dispatch(
        self,
        tool: BaseTool,
        tool_call: ToolCall,
        context: ToolExecutionContext,
        started_at: float,
        execution: ExecutionInfo | None,
        *,
        http_digest: str | None,
        approved_by_user: bool,
    ) -> ToolResult:
        try:
            arguments = _parse_arguments(tool_call.arguments)
            if execution is not None or http_digest is not None:
                # The caller and approval observers may still hold mutable JSON.
                arguments = deepcopy(arguments)
        except (TypeError, ValueError) as exc:
            return self._failure(
                tool_call,
                f"Invalid arguments: {exc}",
                started_at,
            )

        try:
            receipt = await prepare_dispatch(tool, arguments, context)
            if receipt is not None:
                return receipt
        except (KeyError, TypeError, ValueError) as exc:
            if str(exc).startswith("recovery_"):
                return self._failure(tool_call, str(exc), started_at)
            return self._failure(tool_call, f"Invalid arguments: {exc}", started_at)
        except Exception as exc:
            return self._failure(
                tool_call, f"Dispatch refused: {type(exc).__name__}: {exc}", started_at
            )

        desktop = context.metadata.get("desktop_grant", False)
        if (
            desktop or execution is not None
            or hasattr(tool, "execution_info") or http_digest
        ):
            # claim_operation may have yielded. Recompute just before dispatch,
            # then bind this exact authorization to the launcher and snapshot.
            try:
                if (
                    (execution is not None or http_digest is not None or desktop)
                    and not await self._permission_hook.permits_dispatch(
                        context, arguments, execution, approved_by_user=approved_by_user
                    )
                ):
                    context.metadata["operation_no_effect"] = True
                    return self._failure(
                        tool_call,
                        "Dispatch refused: permission changed after approval.",
                        started_at,
                    )
                current = await _execution_info(tool, arguments)
                if (
                    (desktop and not full_control())
                    or current != execution
                    or (http_digest is not None and digest(arguments) != http_digest)
                    or self._lookup_tool(tool_call) is not tool
                    or tool.definition != context.tool_definition
                ):
                    raise ValueError("execution changed")
            except Exception:
                context.metadata["operation_no_effect"] = True
                return self._failure(
                    tool_call,
                    "Dispatch refused: execution changed after approval.",
                    started_at,
                )

        images = (
            isinstance(tool, HttpRequestTool)
            and arguments.get("extract_images") is True
        )
        timeout = self._timeout_seconds or (240.0 if images else 30.0)
        try:
            ensure_active()
            with dispatch_scope(execution, context.metadata.get("operation_id")):
                async with asyncio.timeout(timeout):
                    output = await tool.execute_with_context(arguments, context)
        except ToolNotApplied as exc:
            context.metadata["operation_no_effect"] = True
            return self._failure(tool_call, f"Tool not applied: {exc}", started_at)
        except TimeoutError:
            return self._failure(
                tool_call,
                f"Tool timed out after {timeout:g} seconds.",
                started_at,
            )
        except (KeyError, TypeError, ValueError) as exc:
            return self._failure(
                tool_call,
                f"Invalid arguments: {exc}",
                started_at,
            )
        except Exception as exc:
            return self._failure(
                tool_call,
                f"Tool execution failed: {type(exc).__name__}: {exc}",
                started_at,
            )

        serialized_output = _serialize_output(output)
        evidence_id: str | None = None
        output_sha256: str | None = None
        evidence_error: str | None = None
        if self._output_recorder is not None:
            try:
                recorded = await self._output_recorder.record(
                    context,
                    serialized_output,
                )
            except Exception as exc:
                # 工具副作用已经发生，不能因为证据落盘失败把成功伪装成失败并
                # 诱导模型重试；返回结构化告警，让调用方知道本次不可回读。
                evidence_error = f"{type(exc).__name__}: {exc}"
            else:
                if recorded is not None:
                    evidence_id = recorded.id
                    output_sha256 = recorded.sha256

        output_truncated = len(serialized_output) > self._max_output_chars
        return ToolResult(
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            success=True,
            output=_truncate(serialized_output, self._max_output_chars),
            error=None,
            duration_ms=_duration_ms(started_at),
            evidence_id=evidence_id,
            output_chars=(
                len(serialized_output)
                if evidence_id is not None
                or output_truncated
                or evidence_error is not None
                else None
            ),
            output_sha256=output_sha256,
            output_truncated=True if output_truncated else None,
            evidence_error=evidence_error,
        )

    def _failure(
        self,
        tool_call: ToolCall,
        error: str,
        started_at: float,
    ) -> ToolResult:
        return ToolResult(
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            success=False,
            output=None,
            error=error,
            duration_ms=_duration_ms(started_at),
        )

    async def _complete(
        self,
        context: ToolExecutionContext,
        result: ToolResult,
        hook_runner: ToolHookRunner,
    ) -> ToolResult:
        """发送完成阶段并保持原始工具结果不受观察者影响。"""

        await hook_runner.after_execute(context, result)
        return result


async def _execution_info(
    tool: BaseTool | None, arguments: dict[str, Any]
) -> ExecutionInfo | None:
    describe = getattr(tool, "execution_info", None)
    if describe is None:
        return None
    # Preparing the description reads the executable and named input files.
    info = await asyncio.to_thread(describe, deepcopy(arguments))
    if info is not None and (
        not isinstance(info, ExecutionInfo)
        or info.arguments_sha256 != digest(arguments)
    ):
        raise ValueError("invalid process description")
    return info


def _parse_arguments(arguments: dict[str, Any] | str) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError as exc:
        raise ValueError(f"arguments are not valid JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise TypeError("arguments must be a JSON object")
    return parsed


def _safe_arguments(arguments: dict[str, Any] | str) -> dict[str, Any]:
    """用于审批展示的参数；解析失败时返回空字典而不是抛错。"""
    try:
        return _parse_arguments(arguments)
    except (TypeError, ValueError):
        return {}


def _serialize_output(output: Any) -> str:
    if isinstance(output, str):
        return output
    try:
        return json.dumps(output, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(output)


def _truncate(value: str, limit: int) -> str:
    return value[:limit]


def _duration_ms(started_at: float) -> float:
    return max(0.0, (perf_counter() - started_at) * 1000)
