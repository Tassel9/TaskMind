"""Bind routing decisions to the originating chat task and its permissions."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Literal

from app.decision import Decision, assess
from app.memory.preferences import delivery, mandate, signals
from app.memory.preferences.diagnostics import note

from .neutral_delivery import (
    NeutralPlan,
    plain_name,
    plan,
    terminal_answer,
    undecorate,
    verified_names,
)

Policy = Literal[
    "off", "shadow", "neutral", "restrict", "render", "d3", "semantic", "d4"
]


@dataclass(frozen=True, slots=True)
class Delivery:
    conversation_id: str
    request: str
    plan: NeutralPlan
    instruct: bool
    restrict: bool
    direct: bool = False
    isolated: bool = False
    verify_names: tuple[str, ...] = ()
    guard_memory: bool = False
    single_names: tuple[str, ...] = ()

    @property
    def checks_format(self) -> bool:
        return bool(self.verify_names or self.single_names or self.plan.terminal)

    def clean(self, draft: str) -> str | None:
        if self.plan.terminal:
            return terminal_answer(draft, self.plan.terminal)
        if self.single_names:
            return plain_name(draft, self.single_names)
        return undecorate(draft, self.verify_names)

    def guard_only(self) -> Delivery | None:
        if not self.guard_memory:
            return None
        return Delivery(
            self.conversation_id,
            self.request,
            NeutralPlan(""),
            False,
            False,
            isolated=True,
            guard_memory=True,
        )

    def observe(self, answer: str, ok: bool) -> None:
        # D2 is a shadow comparison. D3 measures the actual saved answer.
        literal = self.plan.literal
        note(
            "neutral_result",
            "observed",
            delivered=ok,
            renderable=literal is not None,
            identical=bool(ok and literal is not None and answer.strip() == literal),
        )


_bound: ContextVar[Delivery | None] = ContextVar("neutral_task", default=None)


def describe(
    policy: Policy,
    cid: str | None,
    text: str,
    *,
    assessment: Decision | None = None,
    strict_list: bool = False,
) -> Delivery | None:
    if policy == "d4":
        from .choice_route import route

        return routed(cid, text, route(text, assessment or assess(text)))
    if policy == "semantic":
        policy = "d3"
    if policy not in ("shadow", "neutral", "restrict", "render", "d3"):
        return None
    decision = assessment or assess(text)
    note(
        "decision_scope",
        decision.mode,
        delegated=decision.delegated,
        personal=decision.personal,
        neutral=decision.neutral,
    )
    note("decision_basis", decision.reason)
    if decision.audience_span is not None:
        start, end = decision.audience_span
        note("decision_audience", decision.audience, start=start, end=end)
    if decision.condition_spans:
        note("decision_conditions", "present", count=len(decision.condition_spans))
    for item in decision.attributes:
        note("decision_" + item.attribute, item.owner, start=item.start, end=item.end)
    if (
        policy == "shadow"
        or not cid
        or signals.private_or_unsafe(text)
        or (policy != "d3" and signals.has_intent(text))
    ):
        return None
    if policy == "d3":
        from .neutral_delivery import plan_closed

        scope = mandate.bind(decision, text)
        if scope.control or scope.persistence or scope.reference:
            return None
        if decision.neutral:
            task = plan_closed(text, decision.mode)
            if strict_list and task and decision.mode == "list" and not task.literal:
                task = NeutralPlan(
                    "逐行抄写本轮提供的全部原始名称，按出现顺序一行一个。"
                    "只写名称，不编号，不补选项，不推荐，不输出任何说明。",
                    no_tools=task.no_tools,
                )
        elif (
            decision.mode in ("fixed", "delegate")
            and delivery.single_name(text)
            and delivery.options(text, bounded=True)
        ):
            # A formatting cue cannot decide a value. The model must ground
            # the answer in the current request, including any veto or limit.
            task = NeutralPlan(
                "只按本轮要求回答。已有指定时照原名返回。先排除不符合限制的项，"
                "只有用户明确委托时才从可行项中选择。按要求只写一个原名。"
                "无法确定可行项时不要猜。"
            )
        else:
            return None
    else:
        task = plan(text, decision.mode) if decision.neutral else None
    if not task:
        return None
    return Delivery(
        cid,
        text,
        task,
        policy in ("neutral", "render", "d3"),
        task.no_tools and policy in ("restrict", "render", "d3"),
        direct=policy == "d3" and task.no_tools and bool(task.literal),
        isolated=policy == "d3",
        verify_names=(
            verified_names(text, task)
            if policy == "d3" and decision.mode == "list"
            else ()
        ),
    )


def routed(cid, text, routing) -> Delivery | None:
    task = describe("d3", cid, text, assessment=routing.decision)
    if not cid:
        return None
    note("choice_route", routing.reason, private=routing.guard_memory)
    if routing.guard_memory or routing.plan:
        if task and task.direct and routing.reason == "enumeration":
            return replace(task, guard_memory=True)
        plan4 = routing.plan or (task.plan if task else NeutralPlan(""))
        if routing.plan and plan4.instruction and len(text) <= 1000:
            # Some adapters interpret a trailing user requirement as a new
            # task. Bind the requirement to the original user-level data.
            plan4 = replace(
                plan4,
                instruction="本轮请求全文如下。\n" + text + "\n" + plan4.instruction,
            )
        choices = ()
        if routing.reason in ("constraint", "specified", "recipient", "delegated"):
            choices = delivery.delegated_options(text)
        return Delivery(
            cid,
            text,
            plan4,
            bool(plan4.instruction),
            plan4.no_tools,
            isolated=True,
            guard_memory=routing.guard_memory,
            single_names=choices,
            verify_names=task.verify_names
            if task and routing.reason == "enumeration"
            else (),
        )
    return task


@contextmanager
def bind(task: Delivery | None) -> Iterator[None]:
    token = _bound.set(task)
    try:
        yield
    finally:
        _bound.reset(token)


def current(cid: str | None, text: str) -> Delivery | None:
    task = _bound.get()
    if task and task.conversation_id == cid and task.request == text:
        return task
    return None
