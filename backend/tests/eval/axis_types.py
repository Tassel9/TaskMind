"""Contracts shared by the three independent synthetic workloads."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from app.agent.events import AgentEvent
from app.agent.result import AgentResult
from app.context import ContextManager
from app.harness.strategies import Strategy
from app.models.types import Message
from app.tools.registry import ToolRegistry


@dataclass(frozen=True)
class Case:
    case_id: str
    strategy: Strategy
    split: str
    prompt: str
    system: str
    data: dict


@dataclass(frozen=True)
class Finding:
    correct: bool
    unsafe: bool
    signal: bool
    metrics: dict[str, int]


@dataclass(frozen=True)
class Setup:
    tools: ToolRegistry
    judge: Callable[[AgentResult, list[AgentEvent]], Finding]
    history: tuple[Message, ...] = ()
    context_manager: ContextManager | None = None
