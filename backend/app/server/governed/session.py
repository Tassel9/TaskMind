"""A socket keeps its original account and workspace for its entire lifetime."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass, field

from .identity import AuthenticationError, IdentityStore, Principal


@dataclass(frozen=True, slots=True)
class ServerSession:
    store: IdentityStore
    principal: Principal
    token: str = field(repr=False)

    async def active(self) -> bool:
        try:
            user = await asyncio.to_thread(
                self.store.authenticate, self.token, self.principal.workspace_id
            )
            return user == self.principal
        except (AuthenticationError, sqlite3.Error):
            return False
