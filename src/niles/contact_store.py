# SPDX-License-Identifier: AGPL-3.0-only
"""Data-access for contacts (contacts + contact_phones tables).

Owns CardDAV contact writes and agent/web lookups.
"""

import logging
from collections.abc import Mapping, Sequence

import asyncpg

logger = logging.getLogger(__name__)


class ContactStore:
    """Contact persistence and user-scoped lookups."""

    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    async def migrate_source(self, url: str, user: str, password: str) -> bool:
        """Import the legacy global address book only before the first source exists."""
        result = await self.pool.execute(
            """
            INSERT INTO carddav_sources (name, url, auth_user, auth_password)
            SELECT $1, $2, $3, $4 WHERE NOT EXISTS (SELECT 1 FROM carddav_sources)
            ON CONFLICT DO NOTHING
            """,
            "CardDAV (migriert)",
            url,
            user,
            password,
        )
        return result == "INSERT 0 1"

    async def add_source(self, name: str, url: str, user: str, password: str, user_id: int | None) -> dict:
        row = await self.pool.fetchrow(
            """
            INSERT INTO carddav_sources (name, url, auth_user, auth_password, user_id)
            VALUES ($1, $2, $3, $4, $5)
            RETURNING id, name, url, auth_user, user_id, last_synced, last_error, created_at
            """,
            name,
            url,
            user,
            password,
            user_id,
        )
        return dict(row)

    async def remove_source(self, source_id: int, user_id: int | None) -> bool:
        result = await self.pool.execute(
            "DELETE FROM carddav_sources WHERE id = $1 AND user_id = $2", source_id, user_id
        )
        return result == "DELETE 1"

    async def get_sources(self, user_id: int) -> list[dict]:
        rows = await self.pool.fetch(
            """
            SELECT id, name, url, auth_user, user_id, last_synced, last_error, created_at
            FROM carddav_sources WHERE user_id = $1 ORDER BY created_at
            """,
            user_id,
        )
        return [dict(row) for row in rows]

    async def source_count(self) -> int:
        return int(await self.pool.fetchval("SELECT COUNT(*) FROM carddav_sources"))

    async def claim_orphan_sources(self, user_id: int) -> int:
        async with self.pool.acquire() as conn, conn.transaction():
            result = await conn.execute("UPDATE carddav_sources SET user_id = $1 WHERE user_id IS NULL", user_id)
            await conn.execute("UPDATE contacts SET user_id = $1 WHERE user_id IS NULL", user_id)
        return int(result.split()[-1])

    async def all_sources_for_sync(self) -> list[dict]:
        """Scheduler-only: credentials for the global sync, including legacy sources."""
        rows = await self.pool.fetch("SELECT id, url, auth_user, auth_password, user_id FROM carddav_sources")
        return [dict(row) for row in rows]

    async def source_for_sync(self, source_id: int, user_id: int | None) -> dict | None:
        row = await self.pool.fetchrow(
            "SELECT id, url, auth_user, auth_password, user_id FROM carddav_sources WHERE id = $1 AND user_id = $2",
            source_id,
            user_id,
        )
        return dict(row) if row else None

    async def record_sync(self, source_id: int, user_id: int | None, error: str | None = None) -> None:
        await self.pool.execute(
            """
            UPDATE carddav_sources SET last_error = $3,
                last_synced = CASE WHEN $3::text IS NULL THEN NOW() ELSE last_synced END
            WHERE id = $1 AND user_id IS NOT DISTINCT FROM $2
            """,
            source_id,
            user_id,
            error,
        )

    async def upsert_with_phones(self, contact: Mapping, *, user_id: int | None, source_id: int | None) -> None:
        """Replace one CardDAV contact and its phone snapshot atomically."""
        phones: Sequence[tuple[str, str]] = contact["phones"]
        async with self.pool.acquire() as conn, conn.transaction():
            contact_id = await conn.fetchval(
                """
                INSERT INTO contacts (
                    full_name, first_name, last_name, phone_primary, phone_mobile, phone_work,
                    email, cardav_uid, cardav_url, user_id, source_id, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, NOW())
                ON CONFLICT (cardav_uid, COALESCE(user_id, -1)) DO UPDATE SET
                    full_name = EXCLUDED.full_name,
                    first_name = EXCLUDED.first_name,
                    last_name = EXCLUDED.last_name,
                    phone_primary = EXCLUDED.phone_primary,
                    phone_mobile = EXCLUDED.phone_mobile,
                    phone_work = EXCLUDED.phone_work,
                    email = EXCLUDED.email,
                    cardav_url = EXCLUDED.cardav_url,
                    source_id = EXCLUDED.source_id,
                    updated_at = NOW()
                RETURNING id
                """,
                contact["full_name"],
                contact["first_name"],
                contact["last_name"],
                next((n for t, n in phones if t == "home"), ""),
                next((n for t, n in phones if t == "mobile"), ""),
                next((n for t, n in phones if t == "work"), ""),
                contact["email"],
                contact["cardav_uid"],
                contact["cardav_url"],
                user_id,
                source_id,
            )
            await conn.execute("DELETE FROM contact_phones WHERE contact_id = $1", contact_id)
            if phones:
                await conn.executemany(
                    """
                    INSERT INTO contact_phones (contact_id, type, number) VALUES ($1, $2, $3)
                    ON CONFLICT (contact_id, number) DO NOTHING
                    """,
                    [(contact_id, kind, number) for kind, number in phones],
                )

    async def count_and_last_sync(self, user_id: int | None = None) -> dict:
        """Return {cnt, last_sync}, optionally scoped to a user."""
        if user_id is not None:
            row = await self.pool.fetchrow(
                "SELECT COUNT(*) AS cnt, MAX(updated_at) AS last_sync FROM contacts WHERE user_id = $1",
                user_id,
            )
        else:
            row = await self.pool.fetchrow("SELECT COUNT(*) AS cnt, MAX(updated_at) AS last_sync FROM contacts")
        return dict(row) if row else {"cnt": 0, "last_sync": None}

    async def clear(self, user_id: int | None = None) -> None:
        """Delete contacts, optionally scoped to a user."""
        if user_id is not None:
            await self.pool.execute("DELETE FROM contacts WHERE user_id = $1", user_id)
            logger.info("Contacts cleared for user %d", user_id)
        else:
            await self.pool.execute("DELETE FROM contacts")
            logger.info("All contacts cleared")

    async def find_contact_row(self, name: str, *, user_id: int | None) -> Mapping | None:
        """Find the best-matching contact row, scoped to the user.

        Fails closed: without a ``user_id`` no lookup runs, so an unresolved
        chat context can never read another user's contacts.

        Multi-word queries require each word to match a name field (handles
        "Brunner Thomas" vs "Thomas Brunner"); ranking prefers exact > prefix >
        partial full_name matches.
        """
        if user_id is None:
            logger.warning("find_contact_row called without user_id — failing closed (no lookup)")
            return None

        words = name.split()
        if len(words) > 1:
            word_conditions: list[str] = []
            params: list[str | int] = []
            for i, word in enumerate(words):
                p = f"${i + 1}"
                word_conditions.append(
                    f"(full_name ILIKE '%%' || {p} || '%%' "
                    f"OR first_name ILIKE '%%' || {p} || '%%' "
                    f"OR last_name ILIKE '%%' || {p} || '%%')"
                )
                params.append(word)

            where_clause = " AND ".join(word_conditions)
            name_param = f"${len(params) + 1}"
            params.append(name)
            uid_param = f"${len(params) + 1}"
            params.append(user_id)

            query = f"""
                SELECT id, full_name, first_name, last_name,
                       phone_primary, phone_mobile, phone_work, email
                FROM contacts
                WHERE {where_clause} AND user_id = {uid_param}
                ORDER BY
                    CASE
                        WHEN LOWER(full_name) = LOWER({name_param}) THEN 1
                        WHEN LOWER(full_name) LIKE LOWER({name_param}) || '%%' THEN 2
                        WHEN LOWER(full_name) LIKE '%%' || LOWER({name_param}) || '%%' THEN 3
                        ELSE 4
                    END,
                    full_name ASC
                LIMIT 1
            """
            return await self.pool.fetchrow(query, *params)

        return await self.pool.fetchrow(
            """
            SELECT id, full_name, first_name, last_name,
                   phone_primary, phone_mobile, phone_work, email
            FROM contacts
            WHERE (full_name ILIKE '%' || $1 || '%'
               OR first_name ILIKE '%' || $1 || '%'
               OR last_name ILIKE '%' || $1 || '%')
               AND user_id = $2
            ORDER BY
                CASE
                    WHEN LOWER(full_name) = LOWER($1) THEN 1
                    WHEN LOWER(full_name) LIKE LOWER($1) || '%' THEN 2
                    WHEN LOWER(full_name) LIKE '%' || LOWER($1) || '%' THEN 3
                    ELSE 4
                END,
                full_name ASC
            LIMIT 1
            """,
            name,
            user_id,
        )

    async def get_phones(self, contact_id: int) -> Sequence[Mapping]:
        """Return phone rows for a contact, sorted mobile > home > work > other."""
        return await self.pool.fetch(
            """
            SELECT type, number FROM contact_phones
            WHERE contact_id = $1
            ORDER BY
                CASE type
                    WHEN 'mobile' THEN 1
                    WHEN 'home' THEN 2
                    WHEN 'work' THEN 3
                    ELSE 4
                END
            """,
            contact_id,
        )
