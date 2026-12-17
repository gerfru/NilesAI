# SPDX-License-Identifier: AGPL-3.0-only
"""User management backed by PostgreSQL."""

import logging
from typing import cast

import asyncpg

from niles.types import UserInfo, UserListItem, UserWithHash

logger = logging.getLogger(__name__)


class UserUnavailable(Exception):
    """The user no longer exists when saving a user-owned record."""


class UserStore:
    """Manage users in PostgreSQL (Google OAuth + password auth)."""

    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    async def initialize(self) -> None:
        """Run post-migration business logic.

        Schema creation is handled by Alembic (see alembic/versions/).
        """
        # Auto-promote: if exactly one active user exists and no admin, make them admin
        admin_count = await self.pool.fetchval("SELECT COUNT(*) FROM users WHERE is_admin = TRUE AND is_active = TRUE")
        if admin_count == 0:
            total = await self.pool.fetchval("SELECT COUNT(*) FROM users WHERE is_active = TRUE")
            if total == 1:
                await self.pool.execute(
                    "UPDATE users SET is_admin = TRUE WHERE id = (SELECT id FROM users WHERE is_active = TRUE LIMIT 1)"
                )
                logger.info("Auto-promoted single existing user to admin")
        logger.info("User store initialized")

    async def get_by_email(self, email: str) -> UserInfo | None:
        """Find an active user by email. Returns dict or None."""
        row = await self.pool.fetchrow(
            "SELECT id, email, display_name, avatar_url, is_admin FROM users WHERE email = $1 AND is_active = TRUE",
            email,
        )
        if row:
            return cast(UserInfo, dict(row))
        return None

    async def get_with_hash(self, email: str) -> UserWithHash | None:
        """Find an active user by email, including password_hash and auth_method."""
        row = await self.pool.fetchrow(
            "SELECT id, email, display_name, avatar_url, password_hash,"
            " auth_method, is_admin FROM users WHERE email = $1"
            " AND is_active = TRUE",
            email,
        )
        if row:
            return cast(UserWithHash, dict(row))
        return None

    async def create_or_update(
        self,
        email: str,
        display_name: str,
        avatar_url: str | None = None,
    ) -> UserInfo | None:
        """Create a new user or update last_login + profile for existing user.

        Used by Google OAuth flow. Sets auth_method='google'.
        First user is automatically promoted to admin.
        Returns None if user exists but is deactivated.
        """
        is_first = await self.pool.fetchval("SELECT COUNT(*) FROM users WHERE is_active = TRUE") == 0
        row = await self.pool.fetchrow(
            """
            INSERT INTO users (email, display_name, avatar_url, auth_method, is_admin)
            VALUES ($1, $2, $3, 'google', $4)
            ON CONFLICT (email) DO UPDATE
            SET display_name = $2, avatar_url = $3, last_login = NOW()
            WHERE users.is_active = TRUE
            RETURNING id, email, display_name, avatar_url, is_admin
            """,
            email,
            display_name,
            avatar_url,
            is_first,
        )
        if row:
            return cast(UserInfo, dict(row))
        return None

    async def create_password_user(
        self,
        email: str,
        display_name: str,
        password_hash: str,
    ) -> UserInfo:
        """Create a user with password authentication.

        First user is automatically promoted to admin.
        """
        is_first = await self.pool.fetchval("SELECT COUNT(*) FROM users WHERE is_active = TRUE") == 0
        row = await self.pool.fetchrow(
            """
            INSERT INTO users (email, display_name, password_hash, auth_method, is_admin)
            VALUES ($1, $2, $3, 'password', $4)
            RETURNING id, email, display_name, avatar_url, is_admin
            """,
            email,
            display_name,
            password_hash,
            is_first,
        )
        return cast(UserInfo, dict(row))

    async def get_by_id(self, user_id: int) -> UserInfo | None:
        """Find an active user by ID. Returns dict or None."""
        row = await self.pool.fetchrow(
            "SELECT id, email, display_name, avatar_url, is_admin FROM users WHERE id = $1 AND is_active = TRUE",
            user_id,
        )
        if row:
            return cast(UserInfo, dict(row))
        return None

    async def get_admin_user_id(self) -> int | None:
        """Return the id of the (single) admin user, if any.

        Used to scope global single-account integrations (e.g. Signal, whose
        phone number is a deployment-wide config, not per-user) to the owner.
        """
        return await self.pool.fetchval(
            "SELECT id FROM users WHERE is_admin = TRUE AND is_active = TRUE ORDER BY id LIMIT 1"
        )

    async def update_password(self, user_id: int, password_hash: str) -> bool:
        """Update password hash and set auth_method to 'password'.

        Also sets auth_method so that Google-OAuth users who receive an
        admin-assigned password can log in via the password form.
        Returns True if updated.
        """
        result = await self.pool.execute(
            "UPDATE users SET password_hash = $1, auth_method = 'password' WHERE id = $2",
            password_hash,
            user_id,
        )
        return result == "UPDATE 1"

    async def update_last_login(self, user_id: int) -> None:
        """Set last_login to current timestamp."""
        await self.pool.execute("UPDATE users SET last_login = NOW() WHERE id = $1", user_id)

    async def list_all(self, *, limit: int = 100, offset: int = 0) -> list[UserListItem]:
        """List all users (for admin page), with pagination."""
        rows = await self.pool.fetch(
            "SELECT id, email, display_name, auth_method, is_admin,"
            " is_active, created_at, last_login FROM users ORDER BY id"
            " LIMIT $1 OFFSET $2",
            limit,
            offset,
        )
        return [cast(UserListItem, dict(r)) for r in rows]

    async def deactivate_user(self, user_id: int) -> bool:
        """Soft-delete: mark user as inactive. Returns True if updated."""
        result = await self.pool.execute(
            "UPDATE users SET is_active = FALSE, deactivated_at = NOW() WHERE id = $1 AND is_active = TRUE",
            user_id,
        )
        return result == "UPDATE 1"

    async def hard_delete_user(self, user_id: int) -> bool:
        """Permanently delete a user and all associated data (GDPR Art. 17).

        Removes, in one transaction:
          - conversations across every channel: ``web-user-{id}`` and the
            user's WhatsApp self-chat ``wa-self-{phone}`` (phone looked up from
            the session). Signal is a single deployment-wide account, so its
            entire history (``signal_messages`` + ``signal-self-*``
            conversations) belongs to the owner and is erased as well.
          - whatsapp_sessions, vikunja_credentials (FK, no ON DELETE CASCADE)
          - the user row (cascades to user_google_tokens, calendar_sources →
            events).

        Returns True if the user was deleted.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # 0. Fail fast for unknown users — never wipe the single-account
                #    Signal history (or anything else) for a user that doesn't exist.
                if not await conn.fetchval("SELECT 1 FROM users WHERE id = $1", user_id):
                    return False

                # 1. Web chat history (keyed by chat_id, no FK)
                await conn.execute("DELETE FROM conversations WHERE chat_id = $1", f"web-user-{user_id}")

                # 2. WhatsApp self-chat history (keyed by the user's own phone)
                wa = await conn.fetchrow("SELECT phone_number FROM whatsapp_sessions WHERE user_id = $1", user_id)
                if wa and wa["phone_number"]:
                    wa_digits = wa["phone_number"].replace("+", "").replace(" ", "")
                    await conn.execute("DELETE FROM conversations WHERE chat_id = $1", f"wa-self-{wa_digits}")

                # 3. Signal: single global account → full history is the owner's
                await conn.execute("DELETE FROM conversations WHERE chat_id LIKE 'signal-self-%'")
                await conn.execute("DELETE FROM signal_messages")

                # 4. FK tables without ON DELETE CASCADE
                await conn.execute("DELETE FROM whatsapp_sessions WHERE user_id = $1", user_id)
                await conn.execute("DELETE FROM vikunja_credentials WHERE user_id = $1", user_id)

                # 5. User row (cascades to user_google_tokens, calendar_sources → events)
                result = await conn.execute("DELETE FROM users WHERE id = $1", user_id)
                deleted = result == "DELETE 1"
                if deleted:
                    logger.info("Hard-deleted user %d and all associated data", user_id)
                return deleted

    async def has_password_users(self) -> bool:
        """Check if any active password-auth users exist (for login page display)."""
        count = await self.pool.fetchval(
            "SELECT COUNT(*) FROM users WHERE auth_method = 'password' AND is_active = TRUE"
        )
        return count > 0
