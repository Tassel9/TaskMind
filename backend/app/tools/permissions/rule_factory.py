"""根据审批选择创建精确规则，并生成用户可读描述。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from app.sandbox.authorization import ExecutionInfo, digest

from ..approval import ApprovalRequest
from .models import ApprovalScope, PermissionEffect, PermissionRule


def build_safe_rule(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    scope: ApprovalScope,
    scope_id: str,
    effect: PermissionEffect = PermissionEffect.ALLOW,
    execution_info: ExecutionInfo | None = None,
) -> PermissionRule:
    """生成只匹配完整参数的规则，避免扩大 Shell 或 HTTP 权限。"""

    # A process signature already covers the full argument digest. Never copy
    # credentials or inline command text into a persisted authorization.
    if execution_info is not None:
        matcher_type = "execution_signature"
        matcher = {"signature": execution_info.signature}
        description = (
            f"{tool_name}（{execution_info.backend}，参数、程序、文件和权限相同）"
        )
    elif tool_name == "http_request":
        matcher_type = "http_arguments_sha256"
        matcher = {"sha256": digest(arguments)}
        description = "允许相同的 HTTP 请求（完整参数相同）"
    else:
        matcher_type = "exact_arguments"
        matcher = {"arguments": arguments}
        description = f"允许调用 {tool_name}（完整参数相同）"
    return PermissionRule(
        id=uuid4().hex,
        tool_name=tool_name,
        scope=scope,
        scope_id=scope_id,
        effect=effect,
        matcher_type=matcher_type,
        matcher=matcher,
        description=description,
        created_at=datetime.now(UTC),
    )


def describe_safe_rule(request: ApprovalRequest) -> str:
    """为审批菜单第 3 项生成用户可读的安全规则描述。"""

    if request.execution_info is not None:
        return "当前会话允许参数、程序、文件和权限完全相同的操作"
    return "当前会话记住该操作（仅完整参数相同时自动通过）"


__all__ = ["build_safe_rule", "describe_safe_rule"]
