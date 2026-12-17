# SPDX-License-Identifier: AGPL-3.0-only
"""Runtime settings validation, coercion, and persistence."""

import httpx

from ..config import Settings, apply_overrides, require_search_key
from ..settings_store import SettingsStore

RESTART_SETTINGS = frozenset(
    {
        "feature_search",
        "signal_api_url",
        "notion_sync_interval",
        "notion_embedding_model",
        "notion_chunk_size",
        "notion_chunk_overlap",
        "notion_similarity_threshold",
    }
)


class SettingsAction:
    """Validate, coerce, and persist runtime settings."""

    def __init__(self, settings_store: SettingsStore, *, http_client: httpx.AsyncClient):
        self.settings_store = settings_store
        self.http_client = http_client

    async def update(self, key: str, value: str, current_settings: Settings) -> Settings:
        """Validate key, coerce type, persist, return new Settings.

        Raises ValueError for unknown keys or persistence failures.
        """
        if key in {"feature_notion", "notion_token", "signal_phone_number"}:
            raise ValueError("Bitte die Verbindungsverwaltung verwenden.")
        if not hasattr(current_settings, key):
            raise ValueError(f"Unbekannte Einstellung: '{key}'")
        parsed: str | bool | int | float
        if key.startswith("feature_") or key == "llm_thinking":
            if value.lower() not in {"true", "false", "1", "0", "on", "off"}:
                raise ValueError("Ungültiger Schalterwert.")
            parsed = value.lower() in ("true", "1", "on")
        elif key in {"notion_sync_interval", "notion_chunk_size", "notion_chunk_overlap"}:
            parsed = int(value)
            if parsed < 0 or (key == "notion_chunk_size" and parsed == 0):
                raise ValueError("Ungültiger Notion-Parameter.")
        elif key == "notion_similarity_threshold":
            parsed = float(value)
            if not 0 <= parsed <= 1:
                raise ValueError("Ungültiger Schwellenwert.")
        else:
            parsed = value
        if key == "feature_search" and parsed:
            require_search_key(current_settings)
        if key in {"notion_chunk_size", "notion_chunk_overlap"}:
            pending = await self.settings_store.get_all()
            pending[key] = parsed
            if int(pending.get("notion_chunk_overlap", current_settings.notion_chunk_overlap)) >= int(
                pending.get("notion_chunk_size", current_settings.notion_chunk_size)
            ):
                raise ValueError("Überlappung muss kleiner als die Chunk-Größe sein.")
        await self.settings_store.set(key, parsed)
        return apply_overrides(current_settings, {key: parsed})

    async def pending_changes(self, active: Settings) -> dict[str, object]:
        """Return only non-secret restart settings which differ from the active process."""
        stored = await self.settings_store.get_all()
        return {key: stored[key] for key in RESTART_SETTINGS if key in stored and stored[key] != getattr(active, key)}

    async def list_ollama_models(self, base_url: str, current_model: str) -> list[dict]:
        """Fetch available models from Ollama.

        Returns list of {name, selected} dicts.
        Raises on connection failure.
        """
        base = base_url.rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        resp = await self.http_client.get(f"{base}/api/tags", timeout=5)
        resp.raise_for_status()
        models = sorted((m["name"] for m in resp.json().get("models", [])), key=str.lower)
        return [{"name": m, "selected": m == current_model} for m in models]
