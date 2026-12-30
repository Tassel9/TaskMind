"""上下文管理器：从完整历史构造每次模型调用实际发送的上下文。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum

from app.harness.preview_v2 import RecordPreview
from app.harness.strategies import current_query
from app.models.types import Message, ModelUsage, ToolDefinition

from .blocks import ConversationBlock, ToolRoundBlock, partition_messages
from .budget import ContextBudgetPolicy, build_budget_policy
from .capabilities import (
    ModelCapabilityRegistry,
    build_model_capability_registry,
)
from .config import ContextSettings
from .cost import FlashCostWindow
from .desktop import DesktopContextBudget
from .elastic import Allocation, BudgetMode, BudgetSignal, SharedComponents, allocate
from .field_preview import field_preview
from .reducers import ConversationReducer, ToolReducer, build_summary_candidate
from .summary import ConversationSummaryState
from .tokens import TokenEstimator, default_token_estimator, request_estimator


class ContextCompactionStage(StrEnum):
    """本次模型请求实际执行到的压缩阶段。"""

    NONE = "none"
    TOOL_RESULTS = "tool_results"
    TOOL_ROUNDS = "tool_rounds"
    TOOL_RESULTS_AND_ROUNDS = "tool_results_and_rounds"
    ROLLING_SUMMARY = "rolling_summary"
    TOOL_AND_ROLLING_SUMMARY = "tool_and_rolling_summary"


@dataclass(frozen=True)
class ContextDecision:
    """一次模型调用最终发送的上下文与预算状态。"""

    messages: tuple[Message, ...]
    tools: tuple[ToolDefinition, ...]
    provider: str | None = None
    model: str | None = None
    original_estimated_input_tokens: int | None = None
    prepared_input_tokens: int | None = None
    estimated_input_tokens: int | None = None
    context_window: int | None = None
    reserved_output_tokens: int | None = None
    safety_margin_tokens: int | None = None
    input_budget: int | None = None
    working_input_budget: int | None = None
    hard_trigger_tokens: int | None = None
    hard_target_tokens: int | None = None
    trigger_tokens: int | None = None
    target_tokens: int | None = None
    tool_result_budget_tokens: int | None = None
    compact_ceiling_tokens: int | None = None
    forced_target_tokens: int | None = None
    tool_result_tokens_before: int = 0
    tool_result_tokens_after: int = 0
    tool_schema_tokens: int = 0
    message_tokens_before: int = 0
    message_tokens_after: int = 0
    unsummarized_conversation_blocks: int = 0
    conversation_block_limit: int | None = None
    conversation_block_triggered: bool = False
    original_usage_ratio: float | None = None
    prepared_usage_ratio: float | None = None
    usage_ratio: float | None = None
    requires_compaction: bool = False
    exceeds_input_budget: bool = False
    capability_source: str | None = None
    trimmed: bool = False
    compaction_stage: ContextCompactionStage = ContextCompactionStage.NONE
    reached_target: bool = True
    needs_next_compaction_stage: bool = False
    compacted_tool_results: int = 0
    removed_tool_rounds: int = 0
    summary_state: ConversationSummaryState | None = None
    summary_updated: bool = False
    summarized_conversation_blocks: int = 0
    summary_usage: ModelUsage = field(default_factory=ModelUsage)
    summary_provider: str | None = None
    summary_model: str | None = None
    summary_duration_ms: float | None = None
    summary_error: str | None = None
    reason: str | None = None
    # Measured after tool projection and before any rolling summary.
    soft_limit_triggered: bool = False
    batch_applied: bool = False
    context_cost_action: str | None = None
    allocation: Allocation | None = None


class ContextManager:
    """准备模型请求上下文，不修改调用方持有的原始历史。"""

    def __init__(
        self,
        estimator: TokenEstimator | None = None,
        *,
        registry: ModelCapabilityRegistry | None = None,
        budget_policy: ContextBudgetPolicy | None = None,
        context_settings: ContextSettings | None = None,
        desktop_budget: DesktopContextBudget | None = None,
        keep_recent_tool_rounds: int | None = None,
        tool_reducer: ToolReducer | None = None,
        conversation_reducer: ConversationReducer | None = None,
    ) -> None:
        settings = context_settings or ContextSettings()
        resolved_keep_recent_tool_rounds = (
            settings.context_keep_recent_tool_rounds
            if keep_recent_tool_rounds is None
            else keep_recent_tool_rounds
        )
        if resolved_keep_recent_tool_rounds < 0:
            raise ValueError("keep_recent_tool_rounds cannot be negative")
        self._estimator = estimator or default_token_estimator()
        self._registry = registry or build_model_capability_registry(
            context_settings=settings
        )
        self._budget_policy = budget_policy or build_budget_policy(settings)
        self._tool_reducer = tool_reducer or ToolReducer(
            keep_recent_tool_rounds=resolved_keep_recent_tool_rounds,
            max_tool_result_chars=settings.context_max_tool_result_chars,
            tool_result_head_chars=settings.context_tool_result_head_chars,
            tool_result_tail_chars=settings.context_tool_result_tail_chars,
            batch_target_ratio=(
                settings.context_tool_batch_target_ratio
                if settings.context_tool_batch_enabled else None
            ),
        )
        self._conversation_reducer = conversation_reducer
        self.flash_cost_enabled = settings.context_flash_cost_enabled
        self._budget_mode = settings.context_budget_mode
        self.desktop_budget = desktop_budget
        self.budget_trace = settings.context_budget_trace
        self._budget_high_ratio = settings.context_budget_high_ratio
        self._max_unsummarized_conversation_blocks = (
            settings.context_max_unsummarized_conversation_blocks
        )

    @property
    def budget_mode(self) -> BudgetMode:
        if self.desktop_budget is not None:
            return self.desktop_budget.mode
        return self._budget_mode

    @property
    def estimator(self) -> TokenEstimator:
        return self._estimator

    @property
    def registry(self) -> ModelCapabilityRegistry:
        return self._registry

    @property
    def keep_recent_tool_rounds(self) -> int:
        """模型请求默认保留的最近历史工具轮数。"""

        return self._tool_reducer.keep_recent_tool_rounds

    async def prepare(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolDefinition] = (),
        model: str | None = None,
        provider: str | None = None,
        max_output_tokens: int | None = None,
        history_count: int | None = None,
        keep_recent_tool_rounds: int | None = None,
        summary_state: ConversationSummaryState | None = None,
        compaction_target_tokens: int | None = None,
        can_retry_summary: Callable[[ModelUsage], bool] | None = None,
        record_preview: RecordPreview | None = None,
        cost_window: FlashCostWindow | None = None,
        budget_signal: BudgetSignal | None = None,
        shared_components: SharedComponents | None = None,
    ) -> ContextDecision:
        """返回模型请求上下文、估算与预算状态。

        ``history_count`` 标记消息序列中已经持久化的历史前缀。只有这个前缀
        中的普通对话可以进入摘要。工具预算针对本次请求中的所有完整工具轮，
        包括当前 Run 内追加的结果。最近若干轮和工具协议配对始终受保护。

        ``compaction_target_tokens`` 覆写本次压缩的目标线（前缀复用期间
        越过强制压缩线时，调用方传"压回软线"的强制目标；缺省用深压目标）。

        若传入 ``can_retry_summary``，重试前用本次摘要的累计用量检查 Run 预算。

        工具结果预算每轮独立核算，超限时先整理旧工具轮；工具整理后仍达到
        日常工作触发线，才推进滚动摘要。模型窗口比例只保留为最终硬保护。
        原始消息始终不变，Task/Memory/运行环境等临时上下文也不会进入摘要。
        """

        if history_count is None:
            history_count = 0
        if history_count < 0 or history_count > len(messages):
            raise ValueError("history_count must be within the messages range")
        resolved_keep_recent_tool_rounds = (
            self._tool_reducer.keep_recent_tool_rounds
            if keep_recent_tool_rounds is None
            else keep_recent_tool_rounds
        )
        if resolved_keep_recent_tool_rounds < 0:
            raise ValueError("keep_recent_tool_rounds cannot be negative")
        if compaction_target_tokens is not None and compaction_target_tokens <= 0:
            raise ValueError("compaction_target_tokens must be greater than zero")

        raw_messages = tuple(messages)
        raw_history = raw_messages[:history_count]
        current_messages = raw_messages[history_count:]
        valid_summary_state = (
            summary_state
            if summary_state is None
            or summary_state.covered_message_count <= len(raw_history)
            else None
        )
        original_messages, _ = build_summary_candidate(
            raw_history,
            current_messages,
            valid_summary_state,
        )

        capabilities = self._registry.lookup(provider, model)
        budget = self._budget_policy.compute(
            capabilities,
            max_output_tokens=max_output_tokens,
        )
        counts = _RequestCounts(self._estimator, tools, model, provider)
        original_estimated = counts.request(original_messages)
        original_usage_ratio = (
            original_estimated / budget.input_budget
            if budget.input_budget > 0
            else None
        )
        tool_schema_tokens = counts.tools()
        message_tokens_before = counts.messages(original_messages)

        tool_result_tokens_before = _estimate_tool_result_tokens(
            original_messages,
            counts.messages,
        )
        allocation = None
        mode = self.budget_mode
        if mode is not BudgetMode.BASE or self.desktop_budget is not None:
            components = (
                shared_components if mode is BudgetMode.SHARED else None
            )
            allocation = allocate(
                mode=mode,
                budget=budget,
                total=original_estimated,
                tool_tokens=tool_result_tokens_before,
                signal=(
                    budget_signal
                    if not history_count and compaction_target_tokens is None
                    and summary_state is None else None
                ),
                high_ratio=self._budget_high_ratio,
                shared_capacity=components.capacity if components else None,
                shared_used=(
                    counts.messages(components.messages) if components else None
                ),
            )
            # Replace only this projection's soft quota. The window, summary
            # targets and the shared policy object remain unchanged.
            budget = replace(budget, tool_result_budget_tokens=allocation.effective)
        request_messages = original_messages
        prepared_input_tokens = original_estimated
        compacted_tool_results = 0
        removed_tool_rounds = 0
        batch_applied = False
        tool_result_tokens_after = tool_result_tokens_before
        tool_requires_reduction = (
            tool_result_tokens_before > budget.tool_result_budget_tokens
        )
        if tool_requires_reduction:
            tool_reduction = self._tool_reducer.project(
                original_messages,
                tool_result_budget_tokens=budget.tool_result_budget_tokens,
                estimate_request=counts.request,
                estimate_tool_results=counts.messages,
                keep_recent_tool_rounds=resolved_keep_recent_tool_rounds,
            )
            request_messages = tool_reduction.messages
            prepared_input_tokens = tool_reduction.estimated_input_tokens
            compacted_tool_results = tool_reduction.compacted_tool_results
            removed_tool_rounds = tool_reduction.removed_tool_rounds
            batch_applied = tool_reduction.batch_applied
            tool_result_tokens_after = tool_reduction.tool_result_tokens_after

            # A complete set of explicitly named fields can fit where an old
            # round would otherwise be lost. Never raise either budget or
            # compete with the existing single-record preview.
            if (
                self.desktop_budget is not None
                and allocation is not None
                and allocation.reason == "headroom"
                and removed_tool_rounds
                and record_preview is None
                and budget_signal is not None
                and any(tool.name == "read_file" for tool in tools)
            ):
                preview = field_preview(
                    original_messages,
                    query=current_query(),
                    keep=resolved_keep_recent_tool_rounds,
                    max_chars=self._tool_reducer.max_tool_result_chars,
                    estimate=counts.request,
                    limit=min(prepared_input_tokens, budget.trigger_tokens - 1),
                )
                if preview:
                    projected, shortened = preview
                    tool_total = _estimate_tool_result_tokens(
                        projected, counts.messages
                    )
                    if tool_total <= min(
                        budget.tool_result_budget_tokens, tool_result_tokens_after
                    ):
                        request_messages = projected
                        prepared_input_tokens = counts.request(projected)
                        tool_result_tokens_after = tool_total
                        removed_tool_rounds = 0
                        compacted_tool_results = shortened
                        allocation = replace(allocation, reason="field_preview")

        covered_message_count = (
            valid_summary_state.covered_message_count
            if valid_summary_state is not None
            else 0
        )
        unsummarized_conversation_blocks = sum(
            isinstance(block, ConversationBlock)
            for block in partition_messages(raw_history[covered_message_count:])
        )
        conversation_block_triggered = (
            unsummarized_conversation_blocks
            > self._max_unsummarized_conversation_blocks
        )
        soft_limit_triggered = prepared_input_tokens >= budget.trigger_tokens
        conversation_requires_compaction = (
            soft_limit_triggered or conversation_block_triggered
        )
        requires_compaction = (
            tool_requires_reduction or conversation_requires_compaction
        )
        current_summary_state = valid_summary_state
        summary_updated = False
        summarized_conversation_blocks = 0
        summary_usage = ModelUsage()
        summary_error: str | None = None
        summary_provider: str | None = None
        summary_model: str | None = None
        summary_duration_ms: float | None = None
        compaction_stage = ContextCompactionStage.NONE
        effective_target_tokens = (
            compaction_target_tokens
            if compaction_target_tokens is not None
            else budget.target_tokens
        )
        reached_target = not requires_compaction or (
            prepared_input_tokens <= effective_target_tokens
            and tool_result_tokens_after <= budget.tool_result_budget_tokens
        )
        if compacted_tool_results and removed_tool_rounds:
            compaction_stage = ContextCompactionStage.TOOL_RESULTS_AND_ROUNDS
        elif removed_tool_rounds:
            compaction_stage = ContextCompactionStage.TOOL_ROUNDS
        elif compacted_tool_results:
            compaction_stage = ContextCompactionStage.TOOL_RESULTS

        cost_action = None
        if (
            self.flash_cost_enabled
            and cost_window is not None
            and soft_limit_triggered
            and not conversation_block_triggered
            and not tool_requires_reduction
            and summary_state is None
            and compaction_target_tokens is None
            and type(self._conversation_reducer) is ConversationReducer
        ):
            cost_action = cost_window.decide(
                provider=provider, model=model, reducer=self._conversation_reducer,
                history=raw_history, current=current_messages, budget=budget,
                prepared=prepared_input_tokens, estimate=counts.messages,
            )

        if (
            conversation_requires_compaction
            and self._conversation_reducer is not None
            and cost_action != "defer"
        ):
            conversation_reduction = await self._conversation_reducer.reduce(
                raw_history=raw_history,
                prepared_messages=request_messages,
                current_messages=current_messages,
                previous_state=valid_summary_state,
                initial_estimated_input_tokens=prepared_input_tokens,
                target_tokens=effective_target_tokens,
                input_budget=budget.input_budget,
                can_retry_summary=can_retry_summary,
                estimate=counts.request,
            )
            request_messages = conversation_reduction.messages
            prepared_input_tokens = conversation_reduction.estimated_input_tokens
            current_summary_state = conversation_reduction.summary_state
            summarized_conversation_blocks = (
                conversation_reduction.summarized_conversation_blocks
            )
            summary_updated = summarized_conversation_blocks > 0
            summary_usage = conversation_reduction.summary_usage
            summary_error = conversation_reduction.error
            summary_provider = conversation_reduction.summary_provider
            summary_model = conversation_reduction.summary_model
            summary_duration_ms = conversation_reduction.summary_duration_ms
            reached_target = (
                conversation_reduction.reached_target
                and tool_result_tokens_after <= budget.tool_result_budget_tokens
            )
            if summary_updated:
                if compaction_stage is ContextCompactionStage.NONE:
                    compaction_stage = ContextCompactionStage.ROLLING_SUMMARY
                else:
                    compaction_stage = ContextCompactionStage.TOOL_AND_ROLLING_SUMMARY

        if record_preview is not None:
            projected = record_preview.project(request_messages)
            if projected is not None:
                # Replace only a reduced tool result, or spend bounded spare room
                # on a reference after whole-round eviction. Never enlarge a receipt.
                reference = len(projected) > len(request_messages)
                ceiling = min(budget.input_budget, prepared_input_tokens)
                if reference:
                    ceiling = min(
                        budget.input_budget,
                        effective_target_tokens,
                        prepared_input_tokens + 256,
                    )
                total = counts.request(projected)
                tool_total = _estimate_tool_result_tokens(projected, counts.messages)
                if total <= ceiling and tool_total <= min(
                    budget.tool_result_budget_tokens, tool_result_tokens_after
                ):
                    request_messages = projected
                    prepared_input_tokens = total

        prepared_usage_ratio = (
            prepared_input_tokens / budget.input_budget
            if budget.input_budget > 0
            else None
        )
        trimmed = request_messages != raw_messages
        exceeds_input_budget = prepared_input_tokens > budget.input_budget
        message_tokens_after = counts.messages(request_messages)
        tool_result_tokens_after = _estimate_tool_result_tokens(
            request_messages,
            counts.messages,
        )
        reached_target = not requires_compaction or (
            prepared_input_tokens <= effective_target_tokens
            and tool_result_tokens_after <= budget.tool_result_budget_tokens
        )
        needs_next_compaction_stage = requires_compaction and not reached_target
        reason = (
            f"original_estimated={original_estimated};"
            f"prepared_input_tokens={prepared_input_tokens};"
            f"input_budget={budget.input_budget};"
            f"working_input_budget={budget.working_input_budget};"
            f"trigger={budget.trigger_tokens};target={budget.target_tokens};"
            f"compact_ceiling={budget.compact_ceiling_tokens};"
            f"forced_target={budget.forced_target_tokens};"
            f"tool_result_budget={budget.tool_result_budget_tokens};"
            f"tool_result_tokens_before={tool_result_tokens_before};"
            f"tool_result_tokens_after={tool_result_tokens_after};"
            f"unsummarized_conversation_blocks="
            f"{unsummarized_conversation_blocks};"
            f"conversation_block_triggered={conversation_block_triggered};"
            f"requires_compaction={requires_compaction};"
            f"exceeds_input_budget={exceeds_input_budget};trimmed={trimmed};"
            f"compaction_stage={compaction_stage.value};"
            f"compacted_tool_results={compacted_tool_results};"
            f"removed_tool_rounds={removed_tool_rounds};"
            f"summary_updated={summary_updated};"
            f"summarized_conversation_blocks="
            f"{summarized_conversation_blocks};"
            f"reached_target={reached_target};"
            f"needs_next_compaction_stage={needs_next_compaction_stage}"
        )
        return ContextDecision(
            messages=request_messages,
            tools=tuple(tools),
            provider=capabilities.provider,
            model=capabilities.model,
            original_estimated_input_tokens=original_estimated,
            prepared_input_tokens=prepared_input_tokens,
            estimated_input_tokens=prepared_input_tokens,
            context_window=budget.context_window,
            reserved_output_tokens=budget.reserved_output_tokens,
            safety_margin_tokens=budget.safety_margin_tokens,
            input_budget=budget.input_budget,
            working_input_budget=budget.working_input_budget,
            hard_trigger_tokens=budget.hard_trigger_tokens,
            hard_target_tokens=budget.hard_target_tokens,
            trigger_tokens=budget.trigger_tokens,
            target_tokens=budget.target_tokens,
            compact_ceiling_tokens=budget.compact_ceiling_tokens,
            forced_target_tokens=budget.forced_target_tokens,
            tool_result_budget_tokens=budget.tool_result_budget_tokens,
            tool_result_tokens_before=tool_result_tokens_before,
            tool_result_tokens_after=tool_result_tokens_after,
            tool_schema_tokens=tool_schema_tokens,
            message_tokens_before=message_tokens_before,
            message_tokens_after=message_tokens_after,
            unsummarized_conversation_blocks=(
                unsummarized_conversation_blocks
            ),
            conversation_block_limit=(
                self._max_unsummarized_conversation_blocks
            ),
            conversation_block_triggered=conversation_block_triggered,
            soft_limit_triggered=soft_limit_triggered,
            batch_applied=batch_applied,
            context_cost_action=cost_action,
            allocation=allocation,
            original_usage_ratio=original_usage_ratio,
            prepared_usage_ratio=prepared_usage_ratio,
            usage_ratio=prepared_usage_ratio,
            requires_compaction=requires_compaction,
            exceeds_input_budget=exceeds_input_budget,
            capability_source=capabilities.source.value,
            trimmed=trimmed,
            compaction_stage=compaction_stage,
            reached_target=reached_target,
            needs_next_compaction_stage=needs_next_compaction_stage,
            compacted_tool_results=compacted_tool_results,
            removed_tool_rounds=removed_tool_rounds,
            summary_state=current_summary_state,
            summary_updated=summary_updated,
            summarized_conversation_blocks=summarized_conversation_blocks,
            summary_usage=summary_usage,
            summary_provider=summary_provider,
            summary_model=summary_model,
            summary_duration_ms=summary_duration_ms,
            summary_error=summary_error,
            reason=reason,
        )

    def recheck_request(
        self,
        decision: ContextDecision,
        *,
        messages: tuple[Message, ...],
        tools: tuple[ToolDefinition, ...],
        max_output_tokens: int | None,
    ) -> ContextDecision:
        """摘要用量触发预算提示或切换工具后，按最终请求重算上限，不再发起摘要。"""

        model, provider = decision.model, decision.provider
        budget = self._budget_policy.compute(
            self._registry.lookup(provider, model), max_output_tokens=max_output_tokens
        )
        counts = _RequestCounts(self._estimator, tools, model, provider)
        estimated = counts.request(messages)
        ratio = estimated / budget.input_budget
        return replace(
            decision,
            messages=messages,
            tools=tools,
            estimated_input_tokens=estimated,
            prepared_input_tokens=estimated,
            input_budget=budget.input_budget,
            reserved_output_tokens=budget.reserved_output_tokens,
            prepared_usage_ratio=ratio,
            usage_ratio=ratio,
            exceeds_input_budget=estimated > budget.input_budget,
            message_tokens_after=counts.messages(messages),
            tool_schema_tokens=counts.tools(),
        )

    def exceeds_unsummarized_block_limit(
        self,
        history: Sequence[Message],
        summary_state: ConversationSummaryState | None,
    ) -> bool:
        """统计未摘要对话块数是否超限（defer 决策必须尊重的陈旧度保护）。

        前缀复用（defer）期间 prepare 只看到续前缀输入，无法统计未摘要
        块数；由调用方（Agent Loop）用持久历史调用本方法，保证摘要不会
        在长时间 defer 中无限陈旧。
        """

        covered = (
            summary_state.covered_message_count if summary_state is not None else 0
        )
        if covered >= len(history):
            return False
        unsummarized = sum(
            isinstance(block, ConversationBlock)
            for block in partition_messages(tuple(history[covered:]))
        )
        return unsummarized > self._max_unsummarized_conversation_blocks


class _RequestCounts:
    """为同一次准备中的各级压缩绑定相同的模型、工具和估算器。"""

    def __init__(
        self,
        estimator: TokenEstimator,
        tools: Sequence[ToolDefinition],
        model: str | None,
        provider: str | None,
    ) -> None:
        self._estimator = request_estimator(estimator)
        self._tools = tools
        self._model = model
        self._provider = provider

    def request(self, messages: Sequence[Message]) -> int:
        return self._estimator.estimate_request(
            messages, tools=self._tools, model=self._model, provider=self._provider
        )

    def messages(self, messages: Sequence[Message]) -> int:
        method = getattr(self._estimator, "estimate_messages", None)
        if callable(method):
            return method(messages, model=self._model, provider=self._provider)
        return self._estimator.estimate_request(
            messages, tools=(), model=self._model, provider=self._provider
        )

    def tools(self) -> int:
        method = getattr(self._estimator, "estimate_tools", None)
        if callable(method):
            return method(self._tools, model=self._model, provider=self._provider)
        return self.request(())


__all__ = ["ContextCompactionStage", "ContextDecision", "ContextManager"]


def _estimate_tool_result_tokens(
    messages: Sequence[Message],
    estimate: Callable[[tuple[Message, ...]], int],
) -> int:
    results = tuple(
        message
        for block in partition_messages(messages)
        if isinstance(block, ToolRoundBlock)
        for message in block.messages[1:]
    )
    return estimate(results)
