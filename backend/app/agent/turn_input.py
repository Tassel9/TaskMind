"""A live main turn inherits its input channel at task creation."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol

from app.models.types import Message


class TurnInput(Protocol):
    conversation_id: str
    run_id: str | None
    initial: tuple[Message, ...]
    steered: bool

    async def admit(self) -> None: ...
    async def take(self, before: str | None = None) -> tuple[Message, ...]: ...
    async def finish_if_empty(self) -> bool: ...


_bound: ContextVar[TurnInput | None] = ContextVar("main_turn_input", default=None)


@contextmanager
def bind_input(channel: TurnInput | None) -> Iterator[None]:
    token = _bound.set(channel)
    try:
        yield
    finally:
        _bound.reset(token)


def current_input(conversation_id: str | None, run_id: str) -> TurnInput | None:
    channel = _bound.get()
    if channel and (
        channel.conversation_id == conversation_id and channel.run_id == run_id
    ):
        return channel
    return None
