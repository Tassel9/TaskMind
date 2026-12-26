"""非文件任务恢复时，用持久化回执判断能否公开模型的完成声明。"""

from __future__ import annotations

from app.checkpoint import SQLiteCheckpointStore
from app.models.types import Message, MessageRole

from .result import AgentResult


async def finalize_recovery(
    store: SQLiteCheckpointStore, result: AgentResult
) -> AgentResult:
    operations = await store.operations(result.run_id)
    unresolved = any(operation.state == "unknown" for operation in operations)
    refused = any(
        (record.result.error or "").startswith(
            ("recovery_unverified:", "recovery_unsupported:")
        )
        for record in result.tool_calls
    )
    if not (unresolved or refused):
        return result

    text = (
        "上次操作缺少可核对的回执，结果待核实。请先检查目标系统的实际记录。"
        if unresolved
        else "恢复时无法安全执行所请求的操作，已停止派发，结果待核实。"
    )
    if not result.ok:
        text = f"运行已停止（{result.stop_reason.value}）。\n{text}"
    final = Message(role=MessageRole.ASSISTANT, content=text)
    # AgentLoop 已暂存恢复期间的文本增量，末条草稿也不能进入历史或学习队列。
    return result.model_copy(
        update={
            "final_message": final,
            "messages": (*result.messages[:-1], final),
            "recovery_pending": True,
        }
    )
