# SPDX-License-Identifier: AGPL-3.0-only
"""Database access for the Today overview."""

from collections.abc import Mapping, Sequence
from datetime import datetime

import asyncpg
from cryptography.fernet import InvalidToken

from .event_store import EventStore
from .types import VikunjaCredentials
from .vikunja_store import VikunjaCredentialStore


class TodayDataError(Exception):
    """Today data could not be loaded from the database."""


class TodayStore:
    def __init__(self, events: EventStore, credentials: VikunjaCredentialStore | None) -> None:
        self.events = events
        self.credentials = credentials

    async def calendar(
        self, user_id: int, start: datetime, end: datetime, limit: int, offset: int, now: datetime
    ) -> tuple[Mapping | None, Sequence[Mapping]]:
        try:
            status = await self.events.sync_status_for_user(user_id)
            if status is None:
                return None, []
            rows = await self.events.overlapping_for_user(start, end, user_id, limit, offset, now)
            return status, rows
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
            raise TodayDataError from exc

    async def task_credentials(self, user_id: int) -> VikunjaCredentials | None:
        if self.credentials is None:
            return None
        try:
            return await self.credentials.get_credentials(user_id, strict=True)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, InvalidToken) as exc:
            raise TodayDataError from exc
