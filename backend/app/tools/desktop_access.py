"""A desktop grant lives only for one connected, interactive main turn."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_grant: ContextVar[tuple[str, Callable[[], bool]] | None] = ContextVar(
    "desktop_full_control", default=None
)


@contextmanager
def desktop_access(
    conversation_id: str, connected: Callable[[], bool] | None
) -> Iterator[None]:
    active = True
    token = _grant.set(
        (conversation_id, lambda: active and connected()) if connected else None
    )
    try:
        yield
    finally:
        active = False  # Revoke copies inherited by asynchronous children too.
        _grant.reset(token)


def full_control() -> bool:
    grant = _grant.get()
    if not grant or not grant[1]():
        return False

    from app.agent.budget_scope import current_budget_scope
    from app.agent.turn_input import current_input

    scope = current_budget_scope.get()
    if not scope or scope.closed or scope.parent is not None:
        return False
    channel = current_input(grant[0], scope.run_id)
    return channel is not None and not getattr(channel, "closed", False)
