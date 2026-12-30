"""Host selection and per-attempt observations for the optional strategies."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum

from .rsi.projection import Projection, Retention


class Strategy(StrEnum):
    BASELINE = "baseline"
    TOOL = "tool_identifier_v1"
    CONTEXT = "record_preview_v1"
    CONTEXT_V2 = "record_preview_v2"
    SPLIT = "isolated_evidence_v1"


def configured() -> Strategy:
    try:
        return Strategy(os.environ.get("TASKMIND_ADAPTIVE_STRATEGY", "baseline"))
    except ValueError:
        logging.getLogger(__name__).warning("Unknown adaptive strategy, using baseline")
        return Strategy.BASELINE


def version(strategy: Strategy) -> str:
    """Stable identifier for this contract. The evaluation also pins source hashes."""
    return hashlib.sha256(f"taskmind/adaptive/1/{strategy.value}".encode()).hexdigest()


@dataclass(slots=True)
class Attempt:
    strategy: Strategy
    query: str = field(repr=False)
    observations: set[Strategy] = field(default_factory=set)
    hits: int = 0
    closed: bool = False
    projection: Projection | None = None


_scope: ContextVar[Attempt | None] = ContextVar("taskmind_strategy", default=None)


@contextmanager
def activate(
    strategy: Strategy, *, query: str = "", rsi_policy: Retention | None = None
) -> Iterator[Attempt]:
    projection = Projection.for_query(rsi_policy, query) if rsi_policy else None
    attempt = Attempt(strategy, query, projection=projection)
    token = _scope.set(attempt)
    try:
        yield attempt
    finally:
        attempt.closed = True
        attempt.query = ""
        _scope.reset(token)


def current_projection() -> Projection | None:
    attempt = _scope.get()
    return attempt.projection if attempt and not attempt.closed else None


def selected() -> Strategy:
    attempt = _scope.get()
    return attempt.strategy if attempt and not attempt.closed else Strategy.BASELINE


def active(strategy: Strategy) -> bool:
    return selected() == strategy


def mark(strategy: Strategy) -> None:
    attempt = _scope.get()
    if attempt and not attempt.closed and attempt.strategy == strategy:
        attempt.hits += 1


def observe(strategy: Strategy) -> None:
    """Record an opportunity once per attempt, independently of treatment."""
    attempt = _scope.get()
    if attempt and not attempt.closed and strategy != Strategy.BASELINE:
        attempt.observations.add(strategy)


def current_query() -> str:
    attempt = _scope.get()
    return attempt.query if attempt and not attempt.closed else ""
