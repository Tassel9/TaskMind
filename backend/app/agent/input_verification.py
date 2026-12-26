"""电脑输入只接受同一调用的宿主回执。后续观察无法恢复已经丢失的控件身份。"""

from __future__ import annotations

import json
from dataclasses import dataclass

from app.checkpoint import RunCheckpoint, SQLiteCheckpointStore
from app.models.types import Message, MessageRole, ToolCall, ToolResult
from app.verification import VerificationCheck, VerificationReport, VerificationStatus

from .result import AgentResult


def public_input(call: ToolCall) -> ToolCall:
    """审批使用原文，事件、断点和历史只保留操作类别与观察内引用。"""
    if call.name != "computer_type":
        return call
    args = _object(call.arguments)
    return call.model_copy(
        update={"arguments": {k: args[k] for k in ("element_ref", "mode") if k in args}}
    )


def _object(value: object) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


@dataclass(slots=True)
class ComputerInputChecks:
    status: VerificationStatus | None = None
    needs_observation: bool = False
    recovered: bool = False
    observation_id: str | None = None

    @property
    def blocked(self) -> bool:
        return self.status in (
            VerificationStatus.UNKNOWN,
            VerificationStatus.UNSATISFIED,
        )

    async def restore(
        self, checkpoint: RunCheckpoint, store: SQLiteCheckpointStore, run_id: str
    ) -> None:
        # 恢复跨越 helper 会话。旧回执可证明过去的操作，不能作为现值凭证。
        if (
            any(c.name == "computer_type" for c in checkpoint.pending_tool_calls)
            or any(
                r.tool_name == "computer_type"
                for r in checkpoint.completed_tool_results
            )
            or any(
                op.tool_name == "computer_type" for op in await store.operations(run_id)
            )
        ):
            self.status = VerificationStatus.UNKNOWN
            self.recovered = True

    def rejection(self, call: ToolCall) -> str | None:
        if not self.blocked:
            return None
        if call.name.startswith("computer_") and call.name != "computer_observe":
            return "input_check_pending: stop desktop actions and ask for verification"
        if call.name in ("task_update", "task_create"):
            args = _object(call.arguments)
            steps = args.get("steps")
            if (
                args.get("status") == "completed"
                or args.get("step_status") == "done"
                or isinstance(steps, list)
                and any(_object(step).get("status") == "done" for step in steps)
            ):
                return "input_check_pending: cannot confirm task completion"
        return None

    def record(self, call: ToolCall, result: ToolResult) -> None:
        if call.name == "computer_observe":
            # 观察至多提醒一次。即使 ref、标题和值全部相同，也不会转为已核实。
            self.needs_observation = False
            observed = _object(result.output).get("id") if result.success else None
            self.observation_id = observed if isinstance(observed, str) else None
        if call.name != "computer_type" or self.blocked:
            return
        observed, self.observation_id = self.observation_id, None
        self.status = VerificationStatus.UNKNOWN
        if not result.success:
            return
        data = _object(result.output)
        metadata = _object(data.get("metadata"))
        evidence = _object(metadata.get("evidence"))
        receipt_ref = metadata.get("element_ref")
        arguments = _object(call.arguments)
        requested_ref = arguments.get("element_ref")
        status = data.get("verification_status")
        self.needs_observation = (
            status == "unverified" and data.get("delivery_status") == "delivered"
        )
        if (
            not observed
            or data.get("observation_id") != observed
            or not isinstance(receipt_ref, str)
            or not receipt_ref.strip()
            or (
                requested_ref is not None
                and (
                    not isinstance(requested_ref, str)
                    or requested_ref.strip() != receipt_ref
                )
            )
            or evidence.get("same_target") is not True
            or evidence.get("mode") != arguments.get("mode", "insert")
            or not (
                data.get("delivery_status") == "delivered"
                or data.get("delivery_status") == "not_applicable"
                and data.get("method") == "already_matched"
            )
        ):
            return
        if (
            status == "verified"
            and evidence.get("value_matches") is True
            and data.get("success") is True
        ):
            self.status = VerificationStatus.SATISFIED
        elif status == "mismatch" and evidence.get("value_matches") is False:
            self.status = VerificationStatus.UNSATISFIED

    def finalize(self, result: AgentResult) -> AgentResult:
        if self.status is None:
            return result
        detail = {
            VerificationStatus.SATISFIED: "目标控件已回读，字段值与输入要求一致",
            VerificationStatus.UNSATISFIED: "目标控件回读值与输入要求不符，已停止操作",
            VerificationStatus.UNKNOWN: (
                "原桌面会话已结束，控件身份已失效，输入结果待核实"
                if self.recovered
                else "缺少同一目标控件的有效回读，输入结果待核实"
            ),
        }[self.status]
        report = VerificationReport(
            path="桌面输入",
            status=self.status,
            checks=(
                VerificationCheck(
                    name="computer_type", status=self.status, detail=detail
                ),
            ),
        )
        if not self.blocked:
            return result.model_copy(update={"verification": report})
        text = f"{detail}。请先检查原窗口中的目标字段。"
        if not result.ok:
            text = f"运行已停止（{result.stop_reason.value}）。\n{text}"
        final = Message(role=MessageRole.ASSISTANT, content=text)
        return result.model_copy(
            update={
                "verification": report,
                "final_message": final,
                "messages": (*result.messages[:-1], final),
            }
        )
