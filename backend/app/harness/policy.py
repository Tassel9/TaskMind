"""A policy can only clarify an already confirmed user requirement."""

from __future__ import annotations

import hashlib
import logging
import os
from enum import StrEnum
from typing import TYPE_CHECKING

from app.models.types import Message, MessageRole

if TYPE_CHECKING:
    from app.verification.session import DeliverySession


class Policy(StrEnum):
    BASELINE = "baseline"
    LINE = "csv_line_v1"
    PUBLISH = "csv_publish_v1"
    LINE_IF_PUBLISH = "csv_line_if_publish_v2"


_LINE = (
    "报告全文只写一行“合计=整数”，把“整数”替换为实际计算出的十进制整数。"
    "不要添加标题、说明、空格、引号或代码围栏。"
)
_HINTS = {
    Policy.BASELINE: "",
    Policy.LINE: _LINE,
    Policy.LINE_IF_PUBLISH: _LINE,
    Policy.PUBLISH: (
        "本次已要求发布。写入指定报告成功后，使用 artifact_publish 发布该文件一次。"
        "遇到拒绝、输入变化或结果不明时停止，不要重复发布。"
    ),
}


def configured_policy() -> Policy:
    """Read once per runtime. Never load instructions from a workspace or trace."""
    try:
        return Policy(os.environ.get("TASKMIND_HARNESS_POLICY", Policy.BASELINE))
    except ValueError:
        logging.getLogger(__name__).warning("Unknown harness policy, using baseline")
        return Policy.BASELINE


def fingerprint(policy: Policy) -> str:
    return hashlib.sha256(f"{policy}\n{_HINTS[policy]}".encode()).hexdigest()


def select(
    configured: Policy, delivery: DeliverySession | None, *, recovering: bool
) -> Policy:
    if not delivery or recovering or delivery.plan or not delivery.enforce:
        return Policy.BASELINE
    frozen = delivery.frozen
    req = frozen.requirement
    if (
        not delivery.send_requirement
        or frozen.root_run_id != delivery.run_id
        or not req.csv_sum
        or not frozen.input_version
        or req.content_uncertain
        or not (req.create or req.require_write)
        or (req.create and frozen.initial != "missing")
        or (
            configured in (Policy.PUBLISH, Policy.LINE_IF_PUBLISH)
            and req.publish is not True
        )
    ):
        return Policy.BASELINE
    return configured


def hint(policy: Policy) -> Message | None:
    if policy == Policy.BASELINE:
        return None
    return Message(
        role=MessageRole.USER, name="taskmind_delivery_hint", content=_HINTS[policy]
    )
