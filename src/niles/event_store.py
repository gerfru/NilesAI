# SPDX-License-Identifier: AGPL-3.0-only
"""Persistence for calendar sources and events."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

import asyncpg

_UPSERT_EVENT_SQL = """
    INSERT INTO events (
        summary, dtstart, dtend, all_day, description, location, caldav_uid,
        caldav_url, source_id, transp, updated_at
    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, NOW())
    ON CONFLICT (caldav_uid) DO UPDATE SET
        summary = EXCLUDED.summary, dtstart = EXCLUDED.dtstart, dtend = EXCLUDED.dtend,
        all_day = EXCLUDED.all_day, description = EXCLUDED.description,
        location = EXCLUDED.location, caldav_url = EXCLUDED.caldav_url,
        source_id = EXCLUDED.source_id, transp = EXCLUDED.transp, updated_at = NOW()
"""


class EventWriteError(RuntimeError):
    """An event or recurring series could not be stored."""


class EventStore:
    """Manage calendar sources and their events."""

    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    async def add_source(
        self,
        name: str,
        url: str,
        source_type: str,
        writable: bool,
        auth_user: str | None,
        auth_password: str | None,
        user_id: int | None,
    ) -> dict | None:
        row = await self.pool.fetchrow(
            """
            INSERT INTO calendar_sources (name, url, source_type, writable, auth_user, auth_password, user_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (url, source_type, (COALESCE(user_id, -1))) DO NOTHING
            RETURNING id, name, url, source_type, writable, enabled, last_synced, last_error, created_at, user_id
            """,
            name,
            url,
            source_type,
            writable,
            auth_user,
            auth_password,
            user_id,
        )
        return dict(row) if row else None

    async def remove_source(self, source_id: int, user_id: int | None) -> bool:
        result = await self.pool.execute(
            "DELETE FROM calendar_sources WHERE id = $1 AND user_id = $2", source_id, user_id
        )
        return result == "DELETE 1"

    async def source_count(self) -> int:
        return int(await self.pool.fetchval("SELECT COUNT(*) FROM calendar_sources"))

    async def get_sources(self, user_id: int | None, limit: int, offset: int) -> list[dict]:
        rows = await self.pool.fetch(
            """
            SELECT id, name, url, source_type, writable, enabled, last_synced, last_error, created_at, user_id
            FROM calendar_sources WHERE user_id = $1 ORDER BY created_at, id LIMIT $2 OFFSET $3
            """,
            user_id,
            limit,
            offset,
        )
        return [dict(row) for row in rows]

    async def get_writable_source(self, user_id: int | None) -> dict | None:
        row = await self.pool.fetchrow(
            """
            SELECT id, name, url, source_type, auth_user, auth_password
            FROM calendar_sources WHERE writable AND enabled AND user_id = $1
            ORDER BY created_at, id LIMIT 1
            """,
            user_id,
        )
        return dict(row) if row else None

    async def claim_orphan_sources(self, user_id: int) -> int:
        result = await self.pool.execute("UPDATE calendar_sources SET user_id = $1 WHERE user_id IS NULL", user_id)
        return int(result.split()[-1])

    async def enabled_sources(self) -> list[dict]:
        """System-level sync across owners."""
        rows = await self.pool.fetch(
            "SELECT id, name, url, source_type, auth_user, auth_password FROM calendar_sources WHERE enabled"
        )
        return [dict(row) for row in rows]

    async def source_for_sync(self, source_id: int, user_id: int | None) -> dict | None:
        row = await self.pool.fetchrow(
            """
            SELECT id, name, url, source_type, auth_user, auth_password
            FROM calendar_sources WHERE id = $1 AND enabled AND user_id = $2
            """,
            source_id,
            user_id,
        )
        return dict(row) if row else None

    async def set_synced(self, source_id: int) -> None:
        await self.pool.execute(
            "UPDATE calendar_sources SET last_synced = NOW(), last_error = NULL WHERE id = $1", source_id
        )

    async def set_error(self, source_id: int, error: str) -> None:
        await self.pool.execute("UPDATE calendar_sources SET last_error = $1 WHERE id = $2", error, source_id)

    @staticmethod
    def _event_args(event: dict, source_id: int | None) -> tuple:
        return (
            event["summary"],
            event["dtstart"],
            event["dtend"],
            event["all_day"],
            event["description"],
            event["location"],
            event["caldav_uid"],
            event["caldav_url"],
            source_id,
            event.get("transp", "OPAQUE"),
        )

    async def upsert_event(self, event: dict, source_id: int | None) -> None:
        await self.pool.execute(_UPSERT_EVENT_SQL, *self._event_args(event, source_id))

    async def save_occurrences(self, event: dict, expanded: list[dict], source_id: int | None) -> None:
        """Replace a recurring series atomically, including an empty window."""
        try:
            if not event.get("rrule"):
                await self.upsert_event(expanded[0], source_id)
                return
            async with self.pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    """
                    DELETE FROM events WHERE source_id IS NOT DISTINCT FROM $1
                      AND (caldav_uid = $2 OR starts_with(caldav_uid, $2 || '@'))
                    """,
                    source_id,
                    event["caldav_uid"],
                )
                if expanded:
                    await conn.executemany(_UPSERT_EVENT_SQL, [self._event_args(occ, source_id) for occ in expanded])
        except asyncpg.PostgresError as exc:
            raise EventWriteError("Could not persist calendar events") from exc

    async def resolve_source_id(self, name: str, user_id: int | None = None) -> int | None:
        """Resolve a calendar source name to its ID (optionally user-scoped)."""
        row = await self.pool.fetchrow(
            "SELECT id FROM calendar_sources WHERE LOWER(name) = LOWER($1) AND ($2::integer IS NULL OR user_id = $2)",
            name,
            user_id,
        )
        return row["id"] if row else None

    async def search(
        self,
        query: str,
        ts_from: datetime | None,
        ts_to: datetime | None,
        source_id: int | None,
        user_id: int | None,
    ) -> Sequence[Mapping]:
        """Search events by keyword and/or date range (max 10, dtstart ASC)."""
        return await self.pool.fetch(
            """
            SELECT e.summary, e.dtstart, e.dtend, e.all_day,
                   e.description, e.location, e.transp
            FROM events e
            LEFT JOIN calendar_sources cs ON e.source_id = cs.id
            WHERE ($1 = '' OR e.summary ILIKE '%' || $1 || '%'
                   OR e.description ILIKE '%' || $1 || '%'
                   OR e.location ILIKE '%' || $1 || '%')
              AND ($2::timestamptz IS NULL OR e.dtstart >= $2)
              AND ($3::timestamptz IS NULL OR e.dtstart <= $3)
              AND ($4::integer IS NULL OR e.source_id = $4)
              AND ($5::integer IS NULL OR cs.user_id = $5)
            ORDER BY e.dtstart ASC
            LIMIT 10
            """,
            query,
            ts_from,
            ts_to,
            source_id,
            user_id,
        )

    async def in_range(
        self,
        date_from: datetime,
        date_to: datetime,
        user_id: int | None = None,
    ) -> Sequence[Mapping]:
        """Fetch events in a date range with their calendar name (for briefings)."""
        return await self.pool.fetch(
            """
            SELECT e.summary, e.dtstart, e.dtend, e.all_day, e.location,
                   cs.name AS calendar_name
            FROM events e
            LEFT JOIN calendar_sources cs ON e.source_id = cs.id
            WHERE e.dtstart >= $1 AND e.dtstart <= $2
              AND ($3::integer IS NULL OR cs.user_id = $3)
            ORDER BY e.dtstart ASC
            """,
            date_from,
            date_to,
            user_id,
        )

    async def sync_status_for_user(self, user_id: int) -> Mapping | None:
        return await self.pool.fetchrow(
            """
            SELECT MIN(last_synced) AS oldest_sync,
                   BOOL_OR(last_error IS NOT NULL OR last_synced IS NULL) AS incomplete
            FROM calendar_sources WHERE user_id = $1 AND enabled
            HAVING COUNT(*) > 0
            """,
            user_id,
        )

    async def overlapping_for_user(
        self, date_from: datetime, date_to: datetime, user_id: int, limit: int, offset: int, now: datetime
    ) -> Sequence[Mapping]:
        """Timed events use local boundaries; iCal DATE values are encoded as midnight UTC."""
        return await self.pool.fetch(
            """
            SELECT e.summary, e.dtstart, e.dtend, e.all_day, cs.name AS calendar_name,
                   (NOT COALESCE(e.all_day, false) AND e.dtend IS NOT NULL
                    AND e.dtend > e.dtstart AND e.dtend <= $8) AS finished,
                   MIN(e.dtstart) FILTER (WHERE NOT COALESCE(e.all_day, false) AND e.dtstart > $8)
                       OVER () AS next_start
            FROM events e
            JOIN calendar_sources cs ON e.source_id = cs.id
            WHERE cs.user_id = $1 AND cs.enabled
              AND e.dtstart < CASE WHEN e.all_day THEN $5::timestamptz ELSE $3::timestamptz END
              AND (CASE WHEN e.dtend > e.dtstart THEN e.dtend
                        ELSE e.dtstart + interval '1 microsecond' END)
                    > CASE WHEN e.all_day THEN $4::timestamptz ELSE $2::timestamptz END
            ORDER BY finished, e.all_day DESC NULLS LAST, e.dtstart ASC, e.summary ASC, e.id ASC
            LIMIT $6 OFFSET $7
            """,
            user_id,
            date_from,
            date_to,
            date_from.replace(tzinfo=UTC),
            date_to.replace(tzinfo=UTC),
            limit,
            offset,
            now,
        )
