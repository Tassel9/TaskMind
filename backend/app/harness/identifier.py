"""Narrow deferred discovery only for unambiguous operation identifiers."""

from __future__ import annotations

import re
from collections.abc import Iterable

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_IDENTIFIER = re.compile(r"[A-Za-z0-9]+(?:[-._:]+[A-Za-z0-9]+)*")


def _parts(name: str) -> tuple[str, ...]:
    return tuple(re.split(r"[-._:]+", _CAMEL.sub("_", name).casefold()))


def unique_identifier(query: str, names: Iterable[str]) -> str | None:
    """Compare whole names and complete MCP operation names, never substrings."""
    query = query.strip()
    if not _IDENTIFIER.fullmatch(query):
        return None
    wanted = _parts(query)
    if len(wanted) < 2:
        return None
    selected = None
    for name in names:
        aliases = [name]
        if name.startswith("mcp__"):
            server, sep, operation = name[5:].partition("__")
            if sep and server and operation:
                aliases.extend((operation, name[5:]))
        if any(wanted == _parts(alias) for alias in aliases):
            if selected is not None:
                return None
            selected = name
    return selected
