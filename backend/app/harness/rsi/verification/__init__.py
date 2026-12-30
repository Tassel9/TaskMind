"""Opt-in counterexample-guided proposal and revision. No deployment access."""

import json
import tempfile
from pathlib import Path

from app.agent.budget import RunBudgetConfig
from app.agent.events import InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.context import ContextManager, ContextSettings
from app.harness.rsi.optimizer import history, pages, prompt
from app.harness.rsi.versions import fingerprint
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings
from app.models.registry import ModelAdapterRegistry
from app.models.types import Message, ModelRequest
from app.tools.builtin.read_file import ReadFileTool
from app.tools.registry import ToolRegistry

from .tool import VerifyCandidate


def finalize_request(request: ModelRequest) -> ModelRequest:
    """Reassert the decision contract after the runtime's generic closing prompt."""
    if request.tools or request.tool_choice:
        raise ValueError("Still in the action phase")
    note = (
        "本轮只交付保留决定，回复必须是单个 JSON 对象，字段只有 keep。"
        "值为你决定保留的已验证 attempt 整数编号数组，最多两个，不重复。"
        '全部放弃时回复 {"keep":[]}。禁止解释、标题和 Markdown。'
    )
    prefix, last = request.messages[:-1], request.messages[-1]
    if last.role == "system":
        ending = last.model_copy(update={"content": (last.content or "") + "\n" + note})
    else:
        prefix = request.messages
        ending = Message(role="system", content=note)
    return request.model_copy(update={"messages": (*prefix, ending)})


def instruction(target, prior, rejected):
    # Use the same explanation of the search domain as one-shot proposals.
    prefix = prompt(target, prior, rejected).split("推断回读成因", 1)[0]
    return prefix + (
        "从你实际看到的 OBS 中找出父版丢失依据且发生回读的具体反例。"
        "先解释反例，再自主决定要尝试的一个参数和引用的反例，调用 verify_candidate。"
        "每项只改父版的一个整数，不能重复已拒或已试的参数组合。"
        "evidence 提供 1 到 8 个已见 OBS 编号。reason 和 prediction 各不超 500 字，"
        "risk 不超 300 字。判断时考虑 count 和 distance 是否同时满足限制。"
        "检查结果只针对所引反例。restored 表示依据已恢复，still_missing 表示仍不可见，"
        "still_rereads 表示仍需回读，regression 表示退步，"
        "not_a_missing_record 表示不是丢行反例。"
        "若只有 recorded，则自行核对方案。失败或部分生效时，"
        "优先针对没解决的反例调整参数再验证。"
        "成功后可试另一项改动，争取覆盖更多反例。所有候选都从原始父版出发。"
        "共有两次工具调用机会，包括回读。每轮至多一次，最多验证两项。"
        "最后只输出 JSON 对象，keep 为保留的已试 attempt 编号数组，至多两项。"
        '没有值得保留的方案时输出 {"keep":[]}。'
    )


class ObservedAdapter(ModelAdapter):
    """Only original summaries in projected read_file receipts establish visibility."""

    def __init__(self, delegate, tool, files):
        super().__init__(delegate.config)
        self.delegate = delegate
        self.tool = tool
        self.files = files
        self.visible = []
        self.actions = 0
        self.invalid = False

    async def close(self):
        pass  # caller owns the transport

    async def complete(self, request):
        if len(self.visible) >= 3:
            raise ValueError("Exceeded proposal request budget")
        by_line = {r.summary(): r.group for r in self.tool.rows.values()}
        paths = {
            c.id: c.arguments.get("path")
            for m in request.messages
            for c in m.tool_calls
            if c.name == "read_file" and isinstance(c.arguments, dict)
        }
        groups = set()
        for msg in request.messages:
            if msg.role != "tool" or msg.name != "read_file":
                continue
            path = paths.get(msg.tool_call_id)
            if path not in self.files:
                continue
            result = json.loads(msg.content)
            if not result.get("success"):
                continue
            original = set(self.files[path].splitlines())
            for line in (result.get("output") or "").splitlines():
                if line in original and line in by_line:
                    groups.add(by_line[line])
        self.visible.append(sorted(groups))
        self.tool.seen.update(groups)
        if self.actions == 2 and not request.tools and not request.tool_choice:
            request = finalize_request(request)
        response = await self.delegate.complete(request)
        calls = response.message.tool_calls
        self.actions += len(calls)
        if (
            len(calls) > 1
            or self.actions > 2
            or any(c.name not in ("verify_candidate", "read_file") for c in calls)
        ):
            self.invalid = True
            # Fail closed before any unbudgeted tool side effect.
            return response.model_copy(
                update={
                    "message": response.message.model_copy(
                        update={"tool_calls": (), "content": '{"keep":[]}'}
                    )
                }
            )
        self.tool.allowed_on_turn = bool(calls and calls[0].name == "verify_candidate")
        return response


async def propose_verified(
    adapter,
    *,
    provider,
    model,
    rows,
    parent_id,
    target,
    proposer,
    prior,
    replay,
    rejected=(),
    feedback=True,
):
    """Run one proposal session with a bound host replay callback and a fresh tool."""
    files = pages(rows, parent_id)
    query = instruction(target, prior, rejected)
    check = VerifyCandidate(
        rows,
        parent_id=parent_id,
        target=target,
        replay=replay,
        feedback=feedback,
        forbidden=[r.attempted for r in rejected],
    )
    observer = ObservedAdapter(adapter, check, files)
    models = ModelAdapterRegistry(ModelSettings.model_construct())
    models.register(provider, lambda _: observer, config=adapter.config, replace=True)
    events = InMemoryEventHandler()
    with tempfile.TemporaryDirectory(prefix="tm-verify-") as tmp:
        for name, body in files.items():
            (Path(tmp) / name).write_bytes(body.encode())
        tools = ToolRegistry()
        tools.register(ReadFileTool(tmp))
        tools.register(check)
        runtime = AgentRuntime(
            models,
            tools,
            provider=provider,
            model=model,
            system_prompt="只使用隔离目录中的统计证据。只读。遵守修改范围，不推测未来的任务。",
            rsi_policy=proposer,
            adaptive_strategy="baseline",
            harness_policy="baseline",
            max_steps=3,
            max_tool_rounds=2,
            max_output_tokens=1800,
            run_budget_config=RunBudgetConfig.model_construct(hard_model_calls=3),
            context_manager=ContextManager(
                context_settings=ContextSettings.model_construct(
                    context_tool_result_budget_ratio=0.70
                )
            ),
        )
        result = await runtime.run(query, history=history(files), event_handler=events)
    end = events.events[-1]
    if (
        end.rsi_policy != proposer.model_dump()
        or check.internal_error
        or result.stop_reason in {"model_error", "context_error"}
    ):
        raise RuntimeError("Incomplete proposal run")
    failure = None
    if not result.ok or observer.invalid:
        failure = "invalid_tool_sequence"
    elif any(not c.result.success for c in result.tool_calls):
        failure = "tool_error"
    offered = []
    if not failure:
        try:
            offered = check.select(result.content)
        except (ValueError, RecursionError):
            failure = "invalid_terminal_decision"
    return dict(
        run_id=result.run_id,
        source_hash=fingerprint(files),
        parent=parent_id,
        proposer=proposer.model_dump(),
        prompt_hash=fingerprint(query),
        raw=result.content,
        visible=observer.visible,
        attempts=check.attempts,
        offered=offered,
        feedback=feedback,
        tools=len(result.tool_calls),
        hits=end.rsi_hits,
        rejected=failure,
        stop=str(result.stop_reason),
    )
