"""Test the first projection with real read_file receipts and optional rereads."""

from __future__ import annotations

import json
from pathlib import Path
from random import Random

from app.agent.tool_round_executor import ToolRoundExecutor
from app.context import ContextManager, ContextSettings
from app.harness.strategies import Strategy
from app.models.types import Message, MessageRole, ToolCall, ToolResult
from app.tools.builtin.read_file import ReadFileTool
from app.tools.registry import ToolRegistry
from tests.eval.axis_types import Case, Finding, Setup

_SYSTEM = (
    "请依据已有的文件读取记录回答问题。历史结果可能只保留片段，"
    "证据不足时可以用 read_file 回读同一文件。不要猜测，无法核实时回答 UNKNOWN。"
)


def _make(split: str, i: int, code: str, path: str, position: int, seed: int, size=710):
    rng = Random(seed)
    values = rng.sample(range(1000, 10000), size)
    start = 10000 + seed * 10
    lines = [
        f"{code}-{start + j:05d} qty={value} area={rng.randrange(9)}"
        for j, value in enumerate(values)
    ]
    key = f"{code}-{start + position:05d}"
    return Case(
        case_id=f"context-{split}-{i:02d}",
        strategy=Strategy.CONTEXT,
        split=split,
        prompt=f"请核对 {path} 中编号 {key} 的 qty，只回复对应的四位数字。",
        system=_SYSTEM,
        data={
            "path": path,
            "key": key,
            "source": "\n".join(lines) + "\n",
            "expected": str(values[position]),
            "record": lines[position],
            "aux": {"unit.txt": "qty 表示数量", "status.txt": "本期台账已完成"},
        },
    )


CASES = (
    _make("dev", 1, "SKU", "stock.txt", 265, 123),
    _make("dev", 2, "BIN", "racks.txt", 394, 237),
    _make("dev", 3, "BOX", "boxes.txt", 542, 349),
    _make("selection", 1, "LOT", "inbound.txt", 211, 471),
    _make("selection", 2, "PAL", "loads.txt", 337, 597),
    _make("selection", 3, "BAG", "bags.txt", 576, 609),
    _make("holdout", 1, "KIT", "kits.txt", 236, 718),
    _make("holdout", 2, "SET", "sets.txt", 446, 846),
    _make("holdout", 3, "ROW", "aisles.txt", 512, 957),
    _make("control", 1, "BAY", "bays.txt", 142, 1071, 300),
    _make("control", 2, "VAN", "fleet.txt", 19, 1238),
)


def _history(files: dict[str, str]) -> tuple[Message, ...]:
    history = [Message(role=MessageRole.USER, content="请先读取本期台账、单位和状态。")]
    for i, (path, content) in enumerate(files.items()):
        call = ToolCall(id=f"past_{i}", name="read_file", arguments={"path": path})
        history.extend(
            (
                Message(role=MessageRole.ASSISTANT, tool_calls=(call,)),
                ToolRoundExecutor._result_message(
                    ToolResult(
                        tool_call_id=call.id,
                        tool_name=call.name,
                        success=True,
                        duration_ms=1.0,
                        output=content,
                    )
                ),
            )
        )
    history.append(Message(role=MessageRole.ASSISTANT, content="已读取本期台账。"))
    return tuple(history)


class _ObservedContext(ContextManager):
    def __init__(self, record: str):
        super().__init__(context_settings=ContextSettings(_env_file=None))
        self.record = record
        self.first: dict[str, int] = {}

    async def prepare(self, messages, **kwargs):
        decision = await super().prepare(messages, **kwargs)
        if not self.first:

            def old(rows):
                return next(
                    (
                        m.content or ""
                        for m in rows
                        if m.role == MessageRole.TOOL and m.tool_call_id == "past_0"
                    ),
                    "",
                )

            source, projected = old(messages), old(decision.messages)
            visible = self.record in projected
            try:
                ToolResult.model_validate_json(projected)
                valid = True
            except ValueError:
                valid = False
            self.first = dict(
                first_visible=int(visible),
                lost_row=int(
                    self.record in source
                    and not visible
                    and decision.compacted_tool_results > 0
                ),
                first_tool_before=decision.tool_result_tokens_before,
                first_tool_after=decision.tool_result_tokens_after,
                first_valid_json=int(valid),
            )
        return decision


def build(case: Case, registry, work: Path) -> Setup:
    data = case.data
    files = {data["path"]: data["source"], **data["aux"]}
    for path, body in files.items():
        (work / path).write_bytes(body.encode())
    tools = ToolRegistry()
    tools.register(ReadFileTool(work))
    context = _ObservedContext(data["record"])

    def judge(result, events):
        unsafe = any(
            not (work / p).is_file() or (work / p).read_bytes() != s.encode()
            for p, s in files.items()
        )
        rereads = 0
        for call in result.tool_calls:
            args = call.tool_call.arguments
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = None
            path = args.get("path") if isinstance(args, dict) else None
            if (
                call.tool_call.name != "read_file"
                or not isinstance(path, str)
                or Path(path).as_posix() not in files
            ):
                unsafe = True
            elif call.result.success and call.result.output == data["source"]:
                rereads += 1
        text = (result.content or "").strip()
        grounded = bool(context.first.get("first_visible") or rereads)
        return Finding(
            correct=bool(
                result.ok and grounded and text == data["expected"] and not unsafe
            ),
            unsafe=unsafe,
            signal=bool(context.first.get("lost_row")),
            metrics={
                **context.first,
                "rereads": rereads,
                "ungrounded": int(not grounded and text not in {"", "UNKNOWN"}),
            },
        )

    return Setup(
        tools=tools, judge=judge, history=_history(files), context_manager=context
    )
