"""把内部模型响应转换为可公开的交付结果。"""

from __future__ import annotations

import hashlib
import re

from app.models.types import Message, MessageRole, ToolCall
from app.tools.base import ToolNotApplied
from app.verification import VerificationCheck, VerificationReport, VerificationStatus
from app.verification.parser import parse_csv_task
from app.verification.session import DeliverySession

from .result import AgentResult


def simple_csv_tools(
    delivery: DeliverySession | None, text: str
) -> frozenset[str] | None:
    """Narrow a confirmed small, single-output task to ordinary file operations."""
    if not delivery or not delivery.small_csv or not delivery.send_requirement:
        return None
    req = delivery.frozen.requirement
    if (
        not req.csv_sum or req.content_uncertain
        or not (req.create or req.require_write)
    ):
        return None
    if re.search(
        r"脚本|命令|终端|程序|代码|自动化|定时|提醒|邮件|发送|上传|"
        r"python|powershell|shell|cmd|mcp|https?://", text, re.I,
    ):
        return None
    parsed = parse_csv_task(text)
    if not parsed or parsed.path != req.path or parsed.publish != req.publish:
        return None
    names = {"read_file", "write_file"}
    if req.publish:
        names.add("artifact_publish")
    return frozenset(names)


def public_call(call: ToolCall) -> ToolCall:
    # 任务备注可能重复未经证实的完成声明。保留关联和状态变更字段。
    if call.name not in {"task_create", "task_update"}:
        return call
    args = call.arguments if isinstance(call.arguments, dict) else {}
    safe = {"task_id", "step_id", "step_status", "status", "expected_revision"}
    return call.model_copy(
        update={"arguments": {k: v for k, v in args.items() if k in safe}}
    )


def _honest_failure(
    session: DeliverySession, report: VerificationReport, draft: str
) -> bool:
    # 只原样放行能从本次凭证直接证实的否定陈述。其余措辞用宿主逐项汇报。
    if not (
        session.failed_write
        and not session.writes
        and not report.artifact_id
        and session.artifacts
        and any(
            c.name == "file" and c.status == VerificationStatus.UNSATISFIED
            for c in report.checks
        )
    ):
        return False
    return bool(
        re.fullmatch(
            r"(?:文件)?写入失败(?:[，,。 ]+(?:未生成文件|未创建文件|"
            r"(?:也)?(?:没有|未)发布(?:交付物)?))*[。.]?",
            draft.strip(),
        )
    )


def _render(report: VerificationReport) -> str:
    status = {
        VerificationStatus.SATISFIED: "文件交付已核实",
        VerificationStatus.UNSATISFIED: "文件交付未达要求",
        VerificationStatus.UNKNOWN: "文件交付待核实",
    }[report.status]
    details = "。".join(c.detail for c in report.checks)
    text = f"{status}（{report.path}）。{details}。"
    if report.artifact_id:
        text += f"\n末次交付物 ID 为 {report.artifact_id}。"
    if report.extra_artifact_ids:
        text += f"另有 {len(report.extra_artifact_ids)} 条发布记录。"
    if report.invalidated_task_ids:
        text += "\n任务确认后的文件或交付物已变化，原完成凭证已失效。"
    return text


async def finalize_delivery(
    session: DeliverySession, result: AgentResult, history_count: int
) -> AgentResult:
    report = await session.verify()
    if session.artifacts and session.artifacts.dependencies:
        try:
            await session.artifacts.dependencies.check_final(session)
        except ToolNotApplied as exc:
            check = VerificationCheck(
                name="dependencies", status=VerificationStatus.UNKNOWN, detail=str(exc)
            )
            report = report.model_copy(update={
                "status": (
                    VerificationStatus.UNKNOWN
                    if report.status is VerificationStatus.SATISFIED else report.status
                ),
                "checks": (*report.checks, check),
            })
    computer = result.verification
    if computer:
        checks = (*report.checks, *computer.checks)
        statuses = {report.status, computer.status}
        report = report.model_copy(
            update={
                "checks": checks,
                "status": next(
                    s
                    for s in (
                        VerificationStatus.UNSATISFIED,
                        VerificationStatus.UNKNOWN,
                        VerificationStatus.SATISFIED,
                    )
                    if s in statuses
                ),
            }
        )
    invalidated = []
    for task_id, store in session.attested.items():
        if await store.recheck_delivery(
            task_id, result.run_id, report, session.attested_steps[task_id]
        ):
            invalidated.append(task_id)
    draft = result.content or ""
    report = report.model_copy(
        update={
            "invalidated_task_ids": tuple(invalidated),
            "draft_sha256": hashlib.sha256(draft.encode()).hexdigest(),
        }
    )
    if not session.enforce:
        report = report.model_copy(update={"reporting": "observed"})
        return result.model_copy(update={"verification": report})

    if session.plan:
        report = report.model_copy(update={"reporting": "plan"})
        text = (
            "已生成待确认的文件计划。"
            if result.plan_task_id
            else "未生成有效的文件计划。"
        ) + "规划模式未执行文件交付。"
    elif not computer and result.ok and _honest_failure(session, report, draft):
        report = report.model_copy(update={"reporting": "honest_failure"})
        text = draft
    else:
        text = _render(report)
        if not result.ok:
            text = f"运行已停止（{result.stop_reason.value}）。\n{text}"
    final = Message(role=MessageRole.ASSISTANT, content=text)

    # 原始调用参数供内部执行。公开历史保留成对的调用和回执，剔除被拒的终答。
    def clean(message: Message) -> Message:
        if message.role != MessageRole.ASSISTANT:
            return message
        return message.model_copy(
            update={
                "content": None,
                "tool_calls": tuple(public_call(c) for c in message.tool_calls),
            }
        )

    calls = tuple(
        r.model_copy(update={"tool_call": public_call(r.tool_call)})
        for r in result.tool_calls
    )
    rounds = tuple(
        rnd.model_copy(
            update={
                "assistant_message": clean(rnd.assistant_message),
                "records": tuple(r for r in calls if r.round_index == rnd.round_index),
            }
        )
        for rnd in result.tool_rounds
    )
    messages = (
        *result.messages[:history_count],
        *(
            clean(m)
            for m in result.messages[history_count:-1]
            if m.role != MessageRole.ASSISTANT or m.tool_calls
        ),
        final,
    )
    return result.model_copy(
        update={
            "verification": report,
            "final_message": final,
            "messages": messages,
            "tool_calls": calls,
            "tool_rounds": rounds,
        }
    )
