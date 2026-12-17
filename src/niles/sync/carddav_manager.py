# SPDX-License-Identifier: AGPL-3.0-only
"""Per-user CardDAV source management (CRUD + sync).

Mirrors the CalendarSourceManager pattern for calendar_sources.
Each user has their own CardDAV sources with encrypted credentials.
"""

import logging
from urllib.parse import urlparse

import httpx
from cryptography.fernet import InvalidToken

from ..contact_store import ContactStore
from ..crypto import FieldEncryptor
from ..network import is_private_host
from ..redaction import redact_credentials
from ..sync.carddav import CardDAVSync

logger = logging.getLogger(__name__)


class CardDAVSourceManager:
    """Manages per-user CardDAV contact sources.

    Responsibilities:
    - CRUD for carddav_sources table
    - Auto-migration of legacy settings_overrides on first startup
    - Sync orchestration across all sources
    - Orphan source claiming for multi-user migration
    """

    def __init__(
        self,
        contacts: ContactStore,
        *,
        encryptor: FieldEncryptor | None = None,
        client: httpx.AsyncClient,
    ):
        self._contacts = contacts
        self._enc = encryptor
        self._client = client

    async def initialize(self, overrides: dict) -> None:
        """Run post-migration business logic."""
        if url := overrides.get("carddav_url"):
            password = overrides.get("carddav_password") or ""
            if self._enc and password and not password.startswith("v1:"):
                password = self._enc.encrypt(password)
            if await self._contacts.migrate_source(url, overrides.get("carddav_user", ""), password):
                logger.info("Migrated legacy CardDAV config to carddav_sources table")
        logger.info("CardDAV source manager initialized")

    # --- CRUD ---

    async def add_source(
        self,
        url: str,
        auth_user: str,
        auth_password: str,
        user_id: int | None = None,
        name: str = "",
    ) -> dict:
        """Add a new CardDAV source. Returns the created row."""
        if not url.startswith("https://"):
            raise ValueError("Nur HTTPS-URLs sind erlaubt")
        parsed = urlparse(url)
        hostname = parsed.hostname or ""
        if is_private_host(hostname):
            raise ValueError("Interne Adressen sind nicht erlaubt")
        if len(url) > 2048:
            raise ValueError("URL ist zu lang (max 2048 Zeichen)")
        if len(name) > 200:
            raise ValueError("Name ist zu lang (max 200 Zeichen)")

        if not name.strip():
            name = url.split("//", 1)[-1].split("/")[0][:80]

        enc_password = self._enc.encrypt(auth_password) if self._enc and auth_password else auth_password
        row = await self._contacts.add_source(
            name.strip(),
            url.strip(),
            auth_user.strip(),
            enc_password,
            user_id,
        )
        logger.info("Added CardDAV source: %s", name)
        return row

    async def remove_source(self, source_id: int, user_id: int | None = None) -> bool:
        """Remove a CardDAV source. Contacts are CASCADE-deleted."""
        removed = await self._contacts.remove_source(source_id, user_id)
        if removed:
            logger.info("Removed CardDAV source %d", source_id)
        return removed

    async def get_sources(self, *, user_id: int) -> list[dict]:
        """List the user's sources without credentials."""
        return await self._contacts.get_sources(user_id)

    async def claim_orphan_sources(self, user_id: int) -> int:
        """Assign orphan sources and their contacts to the given user."""
        return await self._contacts.claim_orphan_sources(user_id)

    async def test_connection(self, url: str, auth_user: str, auth_password: str) -> tuple[bool, str]:
        """Test a CardDAV connection before saving."""
        if not url.startswith("https://"):
            raise ValueError("Nur HTTPS-URLs sind erlaubt")
        parsed = urlparse(url)
        hostname = parsed.hostname or ""
        if is_private_host(hostname):
            raise ValueError("Interne Adressen sind nicht erlaubt")
        sync = CardDAVSync(
            self._contacts,
            carddav_url=url,
            auth=(auth_user, auth_password),
            client=self._client,
        )
        return await sync.test_connection()

    # --- Sync ---

    async def sync_all(self) -> int:
        """Sync all CardDAV sources. Returns total contacts synced."""
        sources = await self._contacts.all_sources_for_sync()
        total = 0
        for src in sources:
            try:
                count = await self._sync_one(src)
                total += count
            except Exception:
                logger.exception("CardDAV sync failed for source %d", src["id"])
        logger.info(
            "CardDAV sync complete: %d contacts from %d sources",
            total,
            len(sources),
        )
        return total

    async def sync_source(self, source_id: int, user_id: int | None = None) -> int | None:
        """Sync a single source by ID. Returns contact count or None."""
        row = await self._contacts.source_for_sync(source_id, user_id)
        if not row:
            return None
        return await self._sync_one(row)

    async def _sync_one(self, src: dict) -> int:
        """Sync a single source row."""
        password = src["auth_password"] or ""
        if self._enc and password:
            try:
                password = self._enc.decrypt(password)
            except InvalidToken:
                logger.error(  # nosemgrep: python-logger-credential-disclosure
                    "CardDAV credential decryption failed for source %s (key mismatch?)",
                    src.get("id"),
                )
                raise

        sync = CardDAVSync(
            self._contacts,
            carddav_url=src["url"],
            auth=(src["auth_user"], password),
            user_id=src["user_id"],
            source_id=src["id"],
            client=self._client,
        )
        try:
            count = await sync.sync_contacts()
        except Exception as exc:
            safe = redact_credentials(str(exc))[:500]
            await self._contacts.record_sync(src["id"], src["user_id"], safe)
            raise
        await self._contacts.record_sync(src["id"], src["user_id"])
        return count
