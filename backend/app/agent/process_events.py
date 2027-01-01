"""Public process receipts for RPC events and SQLite traces.

The live approval gate and the model use the original objects. Only copies
intended for observers pass through this module.
"""

from __future__ import annotations

import json

from app.models.types import Message, MessageRole, ToolCall, ToolResult

from .result import AgentResult, ToolCallRecord


def _process(name: str | None) -> bool:
    return name in {"run_shell_command", "http_request"} or bool(
        name and name.startswith("mcp__")
    )


def _call(call: ToolCall) -> ToolCall:
    if not _process(call.name):
        return call
    # Both raw JSON strings and structured arguments can contain credentials.
    return call.model_copy(update={"arguments": {}})


def _shell_receipt(output: str | None) -> str | None:
    """Keep the host's import receipt, never the command or stdout/stderr."""
    if not output:
        return None
    try:
        data = json.loads(output)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    receipt = {
        key: data[key]
        for key in ("exit_code", "timed_out", "backend", "sandboxed")
        if key in data
    }
    imported = data.get("output_file")
    if isinstance(imported, dict):
        receipt["output_file"] = {
            key: imported[key]
            for key in ("path", "sha256", "version")
            if isinstance(imported.get(key), str)
        }
    return json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))


def _receipt(result: ToolResult) -> ToolResult:
    if not _process(result.tool_name):
        return result
    # A server can echo credentials or a file body even in an error message.
    shell = result.tool_name == "run_shell_command"
    return result.model_copy(
        update={
            "output": _shell_receipt(result.output) if shell else None,
            "error": (
                "网络请求失败" if result.tool_name == "http_request" else "进程调用失败"
            ) if result.error else None,
            "evidence_error": "证据保存失败" if result.evidence_error else None,
        }
    )


def _message(message: Message, process_ids: set[str] | None = None) -> Message:
    if message.role is MessageRole.TOOL and (
        _process(message.name) or (process_ids and message.tool_call_id in process_ids)
    ):
        # Tool messages contain a second, serialized copy of the result.
        return message.model_copy(update={"content": "[进程输出已隐藏]"})
    if not message.tool_calls:
        return message
    return message.model_copy(
        update={"tool_calls": tuple(_call(call) for call in message.tool_calls)}
    )


def _record(record: ToolCallRecord) -> ToolCallRecord:
    return record.model_copy(
        update={"tool_call": _call(record.tool_call), "result": _receipt(record.result)}
    )


def public_event_value(
    value: ToolCall | ToolResult | Message | AgentResult | None,
) -> ToolCall | ToolResult | Message | AgentResult | None:
    """Remove process payloads even when a historical event is loaded again."""
    if value is None:
        return None
    if isinstance(value, ToolCall):
        return _call(value)
    if isinstance(value, ToolResult):
        return _receipt(value)
    if isinstance(value, Message):
        return _message(value)
    process_ids = {
        call.id
        for message in value.messages
        for call in message.tool_calls
        if _process(call.name)
    }
    return value.model_copy(
        update={
            "final_message": _message(value.final_message),
            "messages": tuple(_message(m, process_ids) for m in value.messages),
            "tool_calls": tuple(_record(r) for r in value.tool_calls),
            "tool_rounds": tuple(
                rnd.model_copy(
                    update={
                        "assistant_message": _message(rnd.assistant_message),
                        "records": tuple(_record(r) for r in rnd.records),
                    }
                )
                for rnd in value.tool_rounds
            ),
        }
    )
