"""Optional final-answer verification within the originating agent's budget."""

from __future__ import annotations

from dataclasses import dataclass

from app.context import ContextDecision, ContextManager
from app.memory.preferences import delivery, execution
from app.memory.preferences.diagnostics import note
from app.memory.preferences.service import PreferenceTurn
from app.models.adapter import ModelAdapter
from app.models.prefix import PrefixTracker
from app.models.types import Message, MessageRole, ModelRequest, ModelUsage

from .budget import RunBudgetStatus
from .budget_scope import BudgetScope
from .event_stream import EventEmitter
from .events import AgentEventType
from .runtime_helpers import looks_like_textual_tool_call


@dataclass
class Reviewed:
    message: Message
    spent: bool = False
    usage: ModelUsage | None = None


async def verify(
    turn: PreferenceTurn,
    prompt: str,
    draft: Message,
    *,
    request: ModelRequest,
    step: int,
    can_retry: bool,
    adapter: ModelAdapter,
    budget: BudgetScope,
    emitter: EventEmitter,
    context: ContextManager,
    decision: ContextDecision,
    tracker: PrefixTracker,
) -> Reviewed:
    """Never expose a draft, repeat a tool, or use the result as a learning signal."""
    result = Reviewed(draft)
    work = turn.work
    if not work or work.delivery or not turn.verifies_delivery or not work.attempts:
        return result
    refs = work.attempts[-1]["refs"]
    if not refs:
        note("verification", "not_sent")
        return result
    unknown = delivery.Check().record()
    log = work.delivery
    log.update(
        refs=refs,
        attempt=len(work.attempts),
        kind="unknown",
        first=unknown,
        final=unknown,
        action="abstain",
    )
    if len(turn.selected) != 1 or len(refs) != 1:
        note("verification", "ambiguous")
        return result
    row = turn.selected[0]
    if refs != {row["id"]: row["revision"]}:
        return result
    # Verify the actual adapter payload, including the current user request.
    fact = f"{row['scope']} / {row['field']} = {row['value']}"
    if not any(
        m.name == "taskmind_preference" and fact in (m.content or "")
        for m in request.messages
    ) or not any(
        m.role == MessageRole.USER and not m.name and m.content == prompt
        for m in request.messages
    ):
        note("verification", "unbound")
        return result
    rule = delivery.contract(
        prompt,
        row,
        bounded=turn.choice is not None,
        authorized=bool(turn.mandate and turn.mandate.may_apply),
    )
    if rule is None:
        note("verification", "unsupported")
        return result
    spec = turn.choice
    if spec:
        if (
            refs != {spec.entry_id: spec.revision}
            or spec.choices != rule.choices
            or rule.kind != spec.kind
            or rule.wanted != spec.choices[spec.target]
            or request.tools
            or not await turn.valid()
        ):
            note("verification", "unbound")
            return result
        observed = execution.observe(draft.content or "", spec.choices, spec.kind)
        first = spec.compare(observed)
        log.update(execution=turn.service.execution, shadow=observed.shadow is not None)
    else:
        first = rule.assess(draft.content or "")
    log.update(kind=rule.kind, first=first.record(), final=first.record())
    if spec and first.direction == delivery.UNKNOWN:
        note("verification", "unknown_choice")
        return result
    if not first.failed:
        log["action"] = "pass" if first.ok else "abstain"
        note("verification", log["action"])
        return result
    note(
        "verification",
        "execution_failure",
        direction=first.direction == delivery.NO,
        task=first.task == delivery.NO,
        format=first.format == delivery.NO,
    )
    if rule.formatting_only(first):
        rendered = spec.render_observed(observed) if spec else rule.render()
        check = rule.assess(rendered)
        if check.ok:
            log.update(action="format", final=check.record())
            note("verification", "format_repaired")
            result.message = Message(role=MessageRole.ASSISTANT, content=rendered)
        return result
    log["action"] = "budget_skip"
    if (
        not can_retry
        or budget.parent
        or budget.unknown
        or budget.decision().status != RunBudgetStatus.ACTIVE
    ):
        note("verification", "budget_skip")
        return result
    # Reuse only the already approved context. The temporary instruction
    # contains no draft, stored preference text, or model-supplied facts.
    instruction = Message(
        role=MessageRole.USER,
        name="taskmind_delivery_check",
        content=(
            spec.instruction()
            if spec and turn.service.execution == "e2"
            else rule.instruction()
        ),
    )
    retry = request.model_copy(
        update={
            "messages": (*request.messages, instruction),
            "tools": (),
            "tool_choice": None,
            "max_output_tokens": min(request.max_output_tokens or 128, 128),
        }
    )
    try:
        checked = context.recheck_request(
            decision,
            messages=retry.messages,
            tools=(),
            max_output_tokens=retry.max_output_tokens,
        )
    except Exception:
        log["action"] = "context_error"
        note("verification", "context_error")
        return result
    budget_decision, config = budget.evaluate()
    if (
        checked.exceeds_input_budget
        or budget_decision.status != RunBudgetStatus.ACTIVE
        or budget_decision.chargeable_tokens
        + checked.estimated_input_tokens
        + retry.max_output_tokens
        > config.hard_tokens
    ):
        note("verification", "budget_skip")
        return result
    if not await turn.valid():
        log["action"] = "stale"
        return result
    ticket = await budget.reserve("main")
    if ticket is None:
        note("verification", "budget_skip")
        return result
    result.spent = True
    await emitter.emit(
        AgentEventType.MODEL_STARTED,
        step=step + 1,
        provider=adapter.provider,
        model=retry.model,
        estimated_input_tokens=checked.estimated_input_tokens,
    )
    if not await turn.valid():
        # The slot was reserved before a concurrent control change. Never
        # dispatch after invalidation or release capacity for a second retry.
        log["action"] = "stale"
        return result
    log["action"] = "retry"
    work.sent(retry.messages, turn.selected)
    try:
        with tracker.track(retry):
            response = await adapter.complete(retry)
    except Exception:
        budget.ensure_active()
        log["action"] = "retry_error"
        note("verification", "retry_error")
        return result
    await budget.settle(ticket, response.usage)
    result.usage = response.usage
    await emitter.emit(
        AgentEventType.MODEL_COMPLETED,
        step=step + 1,
        provider=response.provider,
        model=response.model,
        message=None,
        usage=response.usage,
        request_prefix=tracker.observation,
    )
    candidate = response.message
    text = candidate.content or ""
    if (
        candidate.role != MessageRole.ASSISTANT
        or candidate.tool_calls
        or not text.strip()
        or looks_like_textual_tool_call(text)
        or response.finish_reason in ("length", "content_filter", "tool_calls")
    ):
        log["action"] = "invalid_retry"
        note("verification", "invalid_retry")
        return result
    if spec and not await turn.valid():
        log["action"] = "stale"
        return result
    if spec:
        revised = execution.observe(text, spec.choices, spec.kind)
        check = spec.compare(revised)
    else:
        check = rule.assess(text)
    log["retry"] = check.record()
    if spec and rule.formatting_only(check):
        # Keep the raw retry verdict. Serialization is never a second vote
        # or an opportunity to change the model's selected item.
        rendered = spec.render_observed(revised)
        again = execution.observe(rendered, spec.choices, spec.kind)
        if again.index == revised.index and spec.compare(again).ok:
            log["retry_format"] = True
            text, check = rendered, spec.compare(again)
    if check.ok:
        log.update(action="repaired", final=check.record())
        result.message = Message(role=MessageRole.ASSISTANT, content=text)
    else:
        log["action"] = "retry_rejected"
    note("verification", log["action"])
    return result
