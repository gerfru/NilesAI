# SPDX-License-Identifier: AGPL-3.0-only
"""Runtime settings overrides backed by PostgreSQL.

NOTE: JSON serialisation in get_all/set is synchronous (json.loads/dumps).
This is acceptable for the small payloads involved; switch to an async
JSON library only if profiling shows a bottleneck.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import asyncpg
from cryptography.fernet import InvalidToken

if TYPE_CHECKING:
    from .crypto import FieldEncryptor

logger = logging.getLogger(__name__)

# Keys whose values are encrypted at rest when CREDENTIAL_ENCRYPTION_KEY is set.
_ENCRYPTED_KEYS = {"notion_token"}

# Settings that can be changed at runtime via the Settings UI.
# NOTE: CardDAV credentials are now stored in the carddav_sources table
# (managed by CardDAVSourceManager), not in settings_overrides.
EDITABLE_SETTINGS = {
    "llm_base_url",
    "llm_model",
    "llm_thinking",
    "timezone",
    "log_level",
    "feature_whatsapp_send_others",
    "caldav_calendars",
    "feature_signal_send_others",
    "signal_api_url",
    "signal_phone_number",
    # signal_disabled is a runtime-only flag (not a field on the Settings
    # model). It suppresses Signal auto-discovery after intentional disconnect
    # and is persisted here so the flag survives container restarts.
    "signal_disabled",
    "feature_briefing_daily",
    "feature_briefing_weekly",
    "briefing_daily_time",
    "briefing_weekly_time",
    "briefing_channel",
    "weather_latitude",
    "weather_longitude",
    "weather_location_name",
    "feature_search",
    "feature_notion",
    "notion_cleanup_pending",
    "notion_token",
    "notion_sync_interval",
    "notion_embedding_model",
    "notion_chunk_size",
    "notion_chunk_overlap",
    "notion_similarity_threshold",
}

_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


def _validate_key(key: str) -> None:
    """Validate settings key format (lowercase alphanumeric + underscore, max 64 chars)."""
    if not _KEY_PATTERN.match(key):
        raise ValueError(
            f"Invalid settings key format: '{key}' (must be lowercase alphanumeric/underscore, 2-64 chars)"
        )


# ---------------------------------------------------------------------------
# Per-key validators (called by SettingsStore.set)
# ---------------------------------------------------------------------------


def _validate_timezone(value: Any) -> None:
    if isinstance(value, str):
        try:
            ZoneInfo(value)
        except (KeyError, ValueError) as exc:
            raise ValueError(f"Invalid timezone: '{value}' is not a valid IANA timezone") from exc


def _validate_time_format(value: Any) -> None:
    if isinstance(value, str) and not re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", value):
        raise ValueError(f"Invalid time format: '{value}' (expected HH:MM, 00:00–23:59)")


def _validate_latitude(value: Any) -> None:
    if isinstance(value, str) and value:
        try:
            lat = float(value)
        except ValueError:
            raise ValueError(f"Invalid latitude: '{value}' (must be a number)") from None
        if not -90 <= lat <= 90:
            raise ValueError(f"Invalid latitude: {lat} (must be between -90 and 90)")


def _validate_longitude(value: Any) -> None:
    if isinstance(value, str) and value:
        try:
            lon = float(value)
        except ValueError:
            raise ValueError(f"Invalid longitude: '{value}' (must be a number)") from None
        if not -180 <= lon <= 180:
            raise ValueError(f"Invalid longitude: {lon} (must be between -180 and 180)")


def _validate_url(value: Any) -> None:
    if isinstance(value, str) and value:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Invalid URL: '{value}' (must be http:// or https://)")


_VALIDATORS: dict[str, Callable[[Any], None]] = {
    "timezone": _validate_timezone,
    "briefing_daily_time": _validate_time_format,
    "briefing_weekly_time": _validate_time_format,
    "weather_latitude": _validate_latitude,
    "weather_longitude": _validate_longitude,
    "llm_base_url": _validate_url,
    "signal_api_url": _validate_url,
}


class SettingsStore:
    """Persist runtime setting overrides in PostgreSQL."""

    def __init__(self, pool: asyncpg.Pool, *, encryptor: FieldEncryptor | None = None):
        self.pool = pool
        self._enc = encryptor

    async def get_all(self) -> dict[str, Any]:
        """Load all persisted overrides (decrypting sensitive keys)."""
        rows = await self.pool.fetch("SELECT key, value FROM settings_overrides")
        result = {}
        for row in rows:
            try:
                val = json.loads(row["value"])
                if self._enc and row["key"] in _ENCRYPTED_KEYS and isinstance(val, str):
                    val = self._enc.decrypt(val)
                result[row["key"]] = val
            except json.JSONDecodeError, TypeError:
                logger.warning("Corrupted settings override: %s", row["key"])
            except InvalidToken:
                logger.error(
                    "Settings override '%s' could not be decrypted (key mismatch?) — skipping",
                    row["key"],
                )
        return result

    def _encode(self, key: str, value: Any) -> str:
        _validate_key(key)
        if key not in EDITABLE_SETTINGS:
            raise ValueError(f"Setting '{key}' is not editable at runtime")

        # Value length guard for string settings
        if isinstance(value, str) and len(value) > 4096:
            raise ValueError(f"Value for '{key}' exceeds maximum length of 4096 characters")

        validator = _VALIDATORS.get(key)
        if validator is not None:
            validator(value)

        store_value = value
        if self._enc and key in _ENCRYPTED_KEYS and isinstance(store_value, str):
            store_value = self._enc.encrypt(store_value)

        return json.dumps(store_value, ensure_ascii=False)

    async def set(self, key: str, value: Any) -> None:
        """Save a setting override. Raises ValueError for invalid/non-editable keys."""
        await self.set_many({key: value})

    async def enable_notion(self, token: str) -> None:
        """Persist credentials and activation together, without leaking driver details."""
        try:
            await self.set_many({"notion_token": token, "feature_notion": True})
        except (asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
            raise RuntimeError("Could not save Notion settings") from exc

    async def disable_notion(self) -> None:
        """Override environment defaults and retain the cleanup obligation across restarts."""
        try:
            await self.set_many({"notion_token": "", "feature_notion": False, "notion_cleanup_pending": True})
        except (asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
            raise RuntimeError("Could not disable Notion") from exc

    async def set_many(self, values: dict[str, Any]) -> None:
        """Validate the whole change before persisting related overrides atomically."""
        encoded = [(key, self._encode(key, values[key])) for key in sorted(values)]
        async with self.pool.acquire() as conn, conn.transaction():
            for key, payload in encoded:
                await conn.execute(
                    """
                    INSERT INTO settings_overrides (key, value, updated_at)
                    VALUES ($1, $2::jsonb, NOW())
                    ON CONFLICT (key) DO UPDATE
                    SET value = $2::jsonb, updated_at = NOW()
                    """,
                    key,
                    payload,
                )

    async def delete(self, key: str) -> None:
        """Remove a setting override (revert to env/default)."""
        await self.delete_many([key])

    async def delete_many(self, keys: list[str]) -> None:
        """Revert related overrides in one statement."""
        for key in keys:
            _validate_key(key)
        await self.pool.execute("DELETE FROM settings_overrides WHERE key = ANY($1::text[])", keys)
