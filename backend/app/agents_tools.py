"""Child sessions and messaging. The host binds owner, run and request IDs."""

from __future__ import annotations

from abc import abstractmethod
from typing import TYPE_CHECKING, Any

from app.models.types import AgentMode, ToolDefinition
from app.tools.base import BaseTool, ToolNotApplied
from app.tools.hooks import ToolExecutionContext
from app.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from app.delegation import Supervisor


_SESSION = {
    "type": "string",
    "minLength": 1,
    "maxLength": 512,
    "description": "当前会话下已有子会话的 session_id。",
}
_TASK_FIELDS = {
    "task": {"type": "string", "minLength": 1, "maxLength": 12000},
    "session_id": _SESSION,
    "deliver_to": {
        **_SESSION,
        "description": "结果发往另一子会话的 session_id，运行中追加，空闲不唤醒。",
    },
}


def _definition(
    name: str, description: str, properties: dict[str, Any], *required: str
) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=description,
        record_output=False,
        strict=False,
        parameters={
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    )


def _validate(definition: ToolDefinition, arguments: dict[str, Any]) -> None:
    schema = definition.parameters
    fields = schema["properties"]
    if arguments.keys() - fields.keys() or set(schema["required"]) - arguments.keys():
        raise ToolNotApplied(f"Unexpected or missing {definition.name} argument")
    for key, v in arguments.items():
        field = fields[key]
        if field["type"] == "string":
            if (
                not isinstance(v, str)
                or not v.strip()
                or ("maxLength" in field and len(v) > field["maxLength"])
                or ("enum" in field and v not in field["enum"])
            ):
                raise ToolNotApplied(f"Invalid {key}")
        elif field["type"] == "integer":
            if type(v) is not int or not field["minimum"] <= v <= field["maximum"]:
                raise ToolNotApplied(f"Invalid {key}")
        else:
            raise ToolNotApplied(f"Unsupported {key}")


class _AgentTool(BaseTool):
    def __init__(self, supervisor: Supervisor) -> None:
        self._supervisor = supervisor

    async def execute(self, arguments: dict[str, Any]) -> Any:
        raise ToolNotApplied("Subagent tools require host context")

    async def execute_with_context(
        self, arguments: dict[str, Any], context: ToolExecutionContext
    ) -> Any:
        if (
            not context.run_id
            or not context.tool_call.id
            or context.mode == AgentMode.PLAN
            or self._supervisor.closed is True
        ):
            raise ToolNotApplied("Subagent tools require an active normal run")
        _validate(self.definition, arguments)
        owner = context.conversation_id or f"run:{context.run_id}"
        try:
            result = await self._invoke(
                owner, context.run_id, context.tool_call.id, arguments
            )
        except PermissionError as exc:
            raise ToolNotApplied("Child unavailable in this conversation") from exc
        # Successfully routed output belongs in the recipient context. Parents
        # can explicitly fetch the full result via agent_inbox if needed.
        if (
            isinstance(result, dict)
            and result.get("status") == "completed"
            and result.get("delivered_to")
        ):
            return {
                key: result[key]
                for key in ("session_id", "job_id", "status", "delivered_to")
            }
        return result

    @abstractmethod
    async def _invoke(
        self, owner: str, run_id: str, request_id: str, args: dict[str, Any]
    ) -> Any: ...


class OpenAgentSessionTool(_AgentTool):
    definition = _definition(
        "open_agent_session",
        "创建空子会话，返回可供 deliver_to 使用的 session_id，不运行模型。",
        {},
    )

    async def _invoke(self, owner, run_id, request_id, args):
        return await self._supervisor.open_session(owner, run_id, request_id=request_id)


def _session_options(args: dict[str, Any]) -> dict[str, str | None]:
    options = {"session_id": args.get("session_id")}
    if target := args.get("deliver_to"):
        if target == options["session_id"]:
            raise ToolNotApplied("Cannot route a result to the same child session")
        options["deliver_to"] = target
    return options


class DelegateAgentTool(_AgentTool):
    definition = _definition(
        "delegate_agent",
        "委派独立分析并等待结果。新子会话仅见 task 材料，追问传原 session_id。",
        _TASK_FIELDS,
        "task",
    )

    async def _invoke(self, owner, run_id, request_id, args):
        return await self._supervisor.delegate(
            owner,
            run_id,
            args["task"],
            request_id=request_id,
            **_session_options(args),
        )


class SpawnAgentTool(_AgentTool):
    definition = _definition(
        "spawn_agent",
        "后台委派分析。新子会话仅见 task，追问传原 session_id。wait_agent 等待结果。",
        _TASK_FIELDS,
        "task",
    )

    async def _invoke(self, owner, run_id, request_id, args):
        return await self._supervisor.spawn(
            owner,
            run_id,
            args["task"],
            request_id=request_id,
            **_session_options(args),
        )


class WaitAgentTool(_AgentTool):
    definition = _definition(
        "wait_agent",
        "等待子任务，timeout 单位秒。超时返回当前状态，任务继续执行。",
        {
            "job_id": {"type": "string", "minLength": 1, "maxLength": 512},
            "timeout": {"type": "integer", "minimum": 0, "maximum": 20, "default": 8},
        },
        "job_id",
    )

    async def _invoke(self, owner, run_id, request_id, args):
        return await self._supervisor.wait(
            owner, args["job_id"], timeout=args.get("timeout", 8)
        )


class StopAgentTool(_AgentTool):
    definition = _definition(
        "stop_agent",
        "永久停止整个子会话及其待处理任务，停止后无法继续追问。",
        {"session_id": _SESSION},
        "session_id",
    )

    async def _invoke(self, owner, run_id, request_id, args):
        return await self._supervisor.cancel(owner, args["session_id"])


class SendAgentMessageTool(_AgentTool):
    definition = _definition(
        "send_agent_message",
        "发送补充材料，不唤醒。queue 留待下次委派，steer 在执行中下一个模型边界交付。"
        "accepted 表示已入箱。",
        {
            "session_id": _SESSION,
            "text": {"type": "string", "minLength": 1, "maxLength": 4000},
            "delivery": {
                "type": "string",
                "enum": ["queue", "steer"],
                "default": "queue",
            },
        },
        "session_id",
        "text",
    )

    async def _invoke(self, owner, run_id, request_id, args):
        return await self._supervisor.send(
            owner,
            run_id,
            args["session_id"],
            args["text"],
            delivery=args.get("delivery", "queue"),
            request_id=request_id,
        )


class AgentInboxTool(_AgentTool):
    definition = _definition(
        "agent_inbox",
        "读取当前会话子任务完成回执及全文。after 传上次最大 seq，首次省略。",
        {
            "after": {
                "type": "integer",
                "minimum": 0,
                "maximum": 2**63 - 1,
                "default": 0,
            },
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
        },
    )

    async def _invoke(self, owner, run_id, request_id, args):
        return await self._supervisor.inbox(
            owner, after=args.get("after", 0), limit=args.get("limit", 10)
        )


_TOOL_TYPES = (
    OpenAgentSessionTool,
    DelegateAgentTool,
    SpawnAgentTool,
    WaitAgentTool,
    StopAgentTool,
    SendAgentMessageTool,
    AgentInboxTool,
)


def register_agent_tools(registry: ToolRegistry, supervisor: Supervisor) -> None:
    if any(cls.definition.name in registry.names() for cls in _TOOL_TYPES):
        raise ValueError("Subagent tool name already in use")
    for cls in _TOOL_TYPES:
        registry.register(cls(supervisor))


def unregister_agent_tools(registry: ToolRegistry) -> None:
    for cls in _TOOL_TYPES:
        name = cls.definition.name
        if name in registry.names() and isinstance(registry.get(name), cls):
            registry.unregister(name)
