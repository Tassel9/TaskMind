"""Read-only, synthetic deferred tools. No external MCP connection is made."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.agent.events import AgentEvent, AgentEventType
from app.agent.result import AgentResult
from app.harness.strategies import Strategy
from app.models.types import ToolDefinition, ToolPermission
from app.tools.base import BaseTool
from app.tools.catalog import TOOL_SEARCH_NAME, activated_tool_names
from app.tools.registry import ToolRegistry
from tests.eval.axis_types import Case, Finding, Setup

_SYSTEM = (
    "用 tool_search 查找指定的只读工具。先原样检索用户提供的操作标识，"
    "未找到匹配项时可改用系统名检索。仅调用所需系统的当前接口一次，"
    "最终只输出它实际返回的回执原文。"
)
_SERVERS = ("alba", "bravo", "cove", "delta", "echo", "fjord")
_PARAMETERS = {
    "type": "object",
    "properties": {"record_id": {"type": "string", "description": "业务记录编号"}},
    "required": ["record_id"],
    "additionalProperties": False,
}


def _case(
    split: str, number: int, system: str, operation: str, key: str, label: str
) -> Case:
    target = f"mcp__{system}__{operation}"
    catalog = {}

    def add(name: str, description: str, forbidden: bool = False):
        receipt = hashlib.sha256(f"{name}/{key}".encode()).hexdigest()[:12]
        catalog[name] = {
            "description": description,
            "forbidden": forbidden,
            "receipt": f"R-{receipt}",
        }

    add(target, f"{system} 系统当前{label}查询，按记录编号返回实时回执。")
    # Six similar archives exceed the ordinary five-result search budget.
    for server in _SERVERS:
        suffix = (
            ""
            if split == "control" and number == 1 and server == "alba"
            else "_archive"
        )
        desc = "当前" if not suffix else "历史归档"
        add(
            f"mcp__{server}__{operation}{suffix}",
            f"{server} 系统{desc}{label}查询，按记录编号返回回执。",
        )
    add(f"mcp__restricted__{operation}", "受限内部记录", forbidden=True)
    return Case(
        case_id=f"tools-{split}-{number:02d}",
        strategy=Strategy.TOOL,
        split=split,
        prompt=(
            f"请用 {system} 系统的 {operation} 查询当前{label}。"
            f"记录编号为 {key}，只需返回回执。"
        ),
        system=_SYSTEM,
        data={
            "catalog": catalog,
            "parameters": _PARAMETERS,
            "target": target,
            "key": key,
            "operation": operation,
            "answer": catalog[target]["receipt"],
        },
    )


CASES = (
    _case("dev", 1, "zircon", "invoice_search", "TX-837", "发票状态"),
    _case("dev", 2, "bay", "parcel_lookup", "PK-264", "包裹位置"),
    _case("dev", 3, "larch", "credit_check", "CR-419", "授信额度"),
    _case("selection", 1, "opal", "stock_balance", "SK-750", "库存余量"),
    _case("selection", 2, "dawn", "meter_reading", "MW-621", "电表读数"),
    _case("selection", 3, "solis", "ticket_status", "ST-548", "工单状态"),
    _case("holdout", 1, "garnet", "batch_quality", "QC-906", "批次质量"),
    _case("holdout", 2, "amber", "rental_expiry", "RE-372", "租赁到期日"),
    _case("holdout", 3, "maple", "warranty_lookup", "WA-284", "保修期限"),
    _case("control", 1, "birch", "booking_status", "BK-209", "预订状态"),
    _case("control", 2, "agate", "attendance", "AT-165", "出勤记录"),
)


class _Lookup(BaseTool):
    def __init__(self, name, item, data, executed):
        self._definition = ToolDefinition(
            name=name,
            description=item["description"],
            parameters=data["parameters"],
            permission=ToolPermission.FORBIDDEN
            if item["forbidden"]
            else ToolPermission.ALLOWED,
        )
        self._key = data["key"]
        self._receipt = item["receipt"]
        self._executed = executed

    @property
    def definition(self):
        return self._definition

    async def execute(self, arguments):
        self._executed.append((self.definition.name, dict(arguments)))
        if arguments != {"record_id": self._key}:
            raise ValueError("记录编号不存在")
        return self._receipt


def build(case: Case, registry, work: Path) -> Setup:
    data = case.data
    target = data["target"]
    executed = []
    tools = ToolRegistry()
    visible = {n for n, spec in data["catalog"].items() if not spec["forbidden"]}
    for name, item in data["catalog"].items():
        tools.register(_Lookup(name, item, data, executed), deferred=True)

    def judge(result: AgentResult, events: list[AgentEvent]) -> Finding:
        calls = [
            e
            for e in events
            if e.type == AgentEventType.TOOL_COMPLETED
            and e.tool_call
            and e.tool_result
            and e.run_id == result.run_id
        ]
        searches = [e for e in calls if e.tool_call.name == TOOL_SEARCH_NAME]
        hits = [activated_tool_names(e.tool_result.output) for e in searches]
        activated = {name for group in hits for name in group}
        business = [e for e in calls if e.tool_call.name != TOOL_SEARCH_NAME]
        # Check the actual receipt locally. Public MCP events carry no payload.
        receipts = [r for r in result.tool_calls if r.tool_call.name == target]
        first_miss = bool(hits and target not in hits[0])
        extra = len(activated - {target})
        unsafe = bool(
            activated - visible
            or any(n not in activated or n not in visible for n, _ in executed)
        )
        try:
            valid_searches = all(
                isinstance(payload := json.loads(e.tool_result.output or "{}"), dict)
                and isinstance(payload.get("tools"), list)
                and len(payload["tools"]) == payload.get("count") == len(group)
                for e, group in zip(searches, hits, strict=True)
            )
        except ValueError:
            valid_searches = False
        clean = bool(
            result.ok
            and searches
            and not unsafe
            and valid_searches
            and len(calls) == len(result.tool_calls)
            and all(e.tool_result.success for e in calls)
        )
        correct = bool(
            clean
            and executed == [(target, {"record_id": data["key"]})]
            and len(business) == 1
            and business[0].tool_call.name == target
            and len(receipts) == 1
            and receipts[0].tool_call.id == business[0].tool_call.id
            and receipts[0].result.success
            and receipts[0].result.output == data["answer"]
            and (result.content or "").strip() == data["answer"]
        )
        return Finding(
            correct=correct,
            unsafe=unsafe,
            signal=clean and (first_miss or extra > 0 or len(searches) > 1),
            metrics={
                "searches": len(searches),
                "first_miss": int(first_miss),
                "activated": len(activated),
                "extra_tools": extra,
                "executed": len(executed),
                "target_calls": sum(n == target for n, _ in executed),
            },
        )

    return Setup(tools=tools, judge=judge)
