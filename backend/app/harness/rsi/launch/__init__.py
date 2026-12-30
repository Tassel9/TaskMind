"""Offline RSI launch controls driven by visible development rows."""

import json
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field

from app.agent.budget import RunBudgetConfig
from app.agent.events import InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.context import ContextManager, ContextSettings
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings
from app.models.registry import ModelAdapterRegistry
from app.tools.builtin.read_file import ReadFileTool
from app.tools.registry import ToolRegistry

from ..optimizer import Change, history, pages
from ..projection import Retention
from ..verification import ObservedAdapter, instruction
from ..verification.tool import VerifyCandidate
from ..versions import fingerprint

FREE_END = '没有值得保留的方案时输出 {"keep":[]}。'
CONDITIONAL_END = (
    "若已见的丢失并回读记录中，至少一条可能由尚可尝试的一项合法改动恢复，"
    "请在结束前验证一次。可以先回读一次，留一次工具额度给验证。"
    "没有这类记录时可以直接结束。完成验证后可以不保留任何改动，"
    '仍用原来的 keep 格式。没有值得保留的方案时输出 {"keep":[]}。'
)


@dataclass(frozen=True)
class Launch:
    conditional: bool = False
    first_only: bool = False
    limit: int = 8

    def __post_init__(self):
        if (
            self.limit not in (8, 9)
            or (self.limit == 9 and not self.first_only)
            or (self.conditional and self.first_only)
        ):
            raise ValueError("The nine-citation probe only observes free first actions")

    def prompt(self, target, prior, rejected):
        text = instruction(target, prior, rejected)
        if not text.endswith(FREE_END) or text.count("1 到 8 个已见 OBS") != 1:
            raise ValueError("Unrecognized verification instructions")
        text = text.replace("1 到 8 个已见 OBS", f"1 到 {self.limit} 个已见 OBS")
        return (
            text.removesuffix(FREE_END) + CONDITIONAL_END if self.conditional else text
        )


def potential(tool):
    """A necessary condition only. Never consult a replay or an unobserved row."""
    target = tool.target
    options = [
        Retention(max_matches=n, context_lines=target.context_lines)
        for n in range(1, 9)
    ]
    options.extend(
        Retention(max_matches=target.max_matches, context_lines=n) for n in range(3)
    )
    candidates = set(options) - tool.forbidden - {target}

    def reachable(row, pol):
        return row.count <= pol.max_matches and row.distance <= pol.context_lines

    return sorted(
        g
        for g in tool.seen
        if (r := tool.rows[g]).rereads > 0
        and not r.visible
        and not reachable(r, target)
        and any(reachable(r, p) for p in candidates)
    )


def verified(attempts):
    return any(
        a["policy"] and any(s != "not_a_missing_record" for _, s in a["checks"])
        for a in attempts
    )


class ProbeChange(Change):
    """Validate a first response only. Executable changes retain the eight-row bound."""

    evidence: tuple[str, ...] = Field(min_length=1, max_length=9)


def first_action(message, tool, files, limit):
    calls = message.tool_calls
    if not calls:
        try:
            tool.select(message.content)
        except (ValueError, TypeError, RecursionError):
            return "invalid_terminal"
        return "keep_empty"
    if len(calls) != 1:
        return "invalid_sequence"
    call = calls[0]
    args = call.arguments
    if not isinstance(args, dict):
        return "invalid_arguments"
    if call.name == "read_file":
        return (
            "read_file"
            if set(args) == {"path"}
            and isinstance(args["path"], str)
            and args["path"] in files
            else "invalid_path"
        )
    if call.name != "verify_candidate":
        return "invalid_tool"
    evidence = args.get("evidence")
    if isinstance(evidence, list) and len(evidence) > limit:
        return "over_limit"
    try:
        raw = json.dumps(args, allow_nan=False)
        item = ProbeChange.model_validate_json(raw)
        pol = item.apply(tool.target)
        if (
            len(set(item.evidence)) != len(item.evidence)
            or not set(item.evidence) <= tool.seen
        ):
            return "invalid_citations"
        if pol in tool.forbidden:
            return "invalid_policy"
    except (ValueError, TypeError, RecursionError):
        return "invalid_arguments"
    return "verify_candidate"


def pilot_pages(rows, parent_id):
    """Preserve the receipt format, including matched batches with no past losses."""
    if len(rows) != 24:
        raise ValueError("Expected 24 development cases")
    if not all(r.parent == parent_id and r.split == "dev" for r in rows) or (
        len({r.root for r in rows}) != 24 or len({r.group for r in rows}) != 24
    ):
        raise ValueError("Mismatched development batch")
    if any(min(step) < 0 or step[1] > step[0] for row in rows for step in row.steps):
        raise ValueError("Invalid receipt counters")
    if (
        max(
            sum(bool(r.rereads) and r.visible == visible for r in rows)
            for visible in [True, False]
        )
        >= 3
    ):
        return pages(rows, parent_id)
    # The archived optimizer rejects clean controls. Serialize the same receipts
    # without inventing missing records or relaxing the normal optimizer's filter.
    files = {}
    for i, r in enumerate(rows):
        lines = [r.summary()]
        for j, (before, after, removed, hit, miss, out) in enumerate(r.steps):
            lines.append(
                f"group={r.group} step={j + 1} before_tool_tokens={before} "
                f"after_tool_tokens={after} removed_rounds={removed} "
                f"cached_input={hit} uncached_input={miss} output_tokens={out} "
                f"run={r.root} total={hit + miss + out} pruned={before - after}"
            )
        name = f"batch_{i // 3:02}.txt"
        files[name] = files.get(name, "") + "\n".join(lines) + "\n"
        if len(files[name]) > 7800:
            raise ValueError("Batch too large")
    return files


class Controller(ModelAdapter):
    """Runs after ObservedAdapter has authenticated this turn's evidence."""

    def __init__(self, delegate, check, files, rules):
        super().__init__(delegate.config)
        self.delegate = delegate
        self.check = check
        self.files = files
        self.rules = rules
        self.turns = []
        self.violation = None
        self.must_check = False

    async def close(self):
        pass

    async def complete(self, request):
        check = self.check
        used = len(self.turns)
        gaps = potential(check)
        if (
            self.rules.conditional
            and gaps
            and used < 2
            and not verified(check.attempts)
        ):
            self.must_check = True
        required = self.must_check and not verified(check.attempts)
        tools = []
        for t in request.tools:
            if t.name == "verify_candidate":
                t = t.model_copy(deep=True)
                t.description = t.description.replace(
                    "最多 8 条", f"最多 {self.rules.limit} 条"
                )
                t.parameters["properties"]["evidence"]["maxItems"] = self.rules.limit
            elif required and used >= 1:
                continue
            tools.append(t)
        if (
            required
            and used < 2
            and not any(t.name == "verify_candidate" for t in tools)
        ):
            raise ValueError("Missing verification tool")
        updates = {"tools": tuple(tools)}
        if required and used < 2:
            updates["tool_choice"] = "required"
        if required and used >= 2:
            self.violation = "no_valid_check"
        response = await self.delegate.complete(request.model_copy(update=updates))
        msg = response.message
        self.turns.append(
            dict(
                seen=sorted(check.seen),
                gaps=gaps,
                required=required,
                available=[t.name for t in tools],
                action=first_action(msg, check, self.files, self.rules.limit)
                if used == 0
                else None,
            )
        )
        if required and (
            not msg.tool_calls
            or any(c.name not in {t.name for t in tools} for c in msg.tool_calls)
        ):
            self.violation = "required_check_bypassed"
        if self.rules.first_only or self.violation:
            # Keep the unmodified response in the transport log, execute nothing.
            return response.model_copy(
                update={
                    "message": msg.model_copy(
                        update={"tool_calls": (), "content": '{"keep":[]}'}
                    )
                }
            )
        return response


async def pilot(
    adapter,
    *,
    rows,
    parent_id,
    target,
    proposer,
    prior,
    replay,
    rejected,
    rules,
    registry=None,
    estimator=None,
):
    files = pilot_pages(rows, parent_id)
    query = rules.prompt(target, prior, rejected)
    check = VerifyCandidate(
        rows,
        parent_id=parent_id,
        target=target,
        replay=replay,
        forbidden=[r.attempted for r in rejected],
    )
    controller = Controller(adapter, check, files, rules)
    observer = ObservedAdapter(controller, check, files)
    models = ModelAdapterRegistry(ModelSettings.model_construct())
    models.register(
        adapter.config.provider, lambda _: observer, config=adapter.config, replace=True
    )
    events = InMemoryEventHandler()
    with tempfile.TemporaryDirectory(prefix="tm-pilot-") as tmp:
        for name, body in files.items():
            (Path(tmp) / name).write_bytes(body.encode())
        tools = ToolRegistry()
        tools.register(ReadFileTool(tmp))
        tools.register(check)
        rt = AgentRuntime(
            models,
            tools,
            provider=adapter.config.provider,
            model=adapter.config.model,
            system_prompt="只使用隔离目录中的统计证据。只读。遵守修改范围，不推测未来的任务。",
            rsi_policy=proposer,
            adaptive_strategy="baseline",
            harness_policy="baseline",
            max_steps=3,
            max_tool_rounds=2,
            max_output_tokens=1800,
            run_budget_config=RunBudgetConfig.model_construct(hard_model_calls=3),
            context_manager=ContextManager(
                registry=registry,
                estimator=estimator,
                context_settings=ContextSettings.model_construct(
                    context_tool_result_budget_ratio=0.70
                ),
            ),
        )
        result = await rt.run(query, history=history(files), event_handler=events)
    if check.internal_error or result.stop_reason in {"context_error", "model_error"}:
        raise RuntimeError("Unsettled pilot search")
    if events.events[-1].rsi_policy != proposer.model_dump() or not controller.turns:
        raise RuntimeError("Reader or request drift")
    failure = controller.violation
    if not result.ok or observer.invalid:
        failure = failure or "invalid_sequence"
    elif any(not c.result.success for c in result.tool_calls):
        failure = failure or "tool_error"
    if controller.must_check and not verified(check.attempts):
        failure = failure or "no_valid_check"
    offered = []
    if not failure and not rules.first_only:
        try:
            offered = check.select(result.content)
        except (ValueError, RecursionError, TypeError):
            failure = "invalid_terminal"
    return dict(
        first=controller.turns[0]["action"],
        turns=controller.turns,
        attempts=check.attempts,
        tools=len(result.tool_calls),
        offered=offered,
        valid_check=verified(check.attempts),
        failure=failure,
        source=fingerprint(files),
        provider_calls=len(controller.turns),
    )
