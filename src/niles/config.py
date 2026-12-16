# SPDX-License-Identifier: AGPL-3.0-only
"""Niles configuration via Pydantic Settings."""

import hashlib
import hmac
import logging
import secrets

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    # Logging
    log_level: str = "INFO"

    # Ollama (runs natively on the host for full GPU performance)
    llm_base_url: str = "http://host.docker.internal:11434/v1"
    llm_model: str = "qwen3:8b"
    llm_thinking: bool = False  # enable model chain-of-thought (e.g. qwen3 <think>); off is faster
    llm_temperature_tools: float = 0.35  # temperature when tools are available
    llm_temperature_chat: float = 0.3  # temperature for pure chat (no tools)
    llm_max_tokens: int = 4096  # max completion tokens per LLM call
    llm_timeout: float = 120.0  # max seconds per LLM request (local model can be slow)
    llm_num_ctx: int = 8192  # Ollama context window (input+output); default would otherwise be ~2048
    mcp_max_result_tokens: int = 3000  # cap a single MCP tool result (approx. tokens)

    # PostgreSQL (bestehende Verbindung)
    postgres_host: str = "evolution_postgres"
    postgres_port: int = 5432
    postgres_db: str = "evolution_db"
    postgres_user: str = "evolution"
    postgres_password: str = Field(
        validation_alias="EVOLUTION_POSTGRES_PASSWORD",
    )

    # Evolution API (WhatsApp)
    evolution_api_url: str = "http://evolution_api:8080"
    evolution_api_key: str = Field(min_length=1, validation_alias="EVOLUTION_API_KEY")
    evolution_instance: str = "niles-whatsapp"

    # Internal base URL for webhooks (Evolution API → Niles Core, Docker-internal)
    webhook_base_url: str = "http://niles_core:8000"

    @property
    def webhook_token(self) -> str:
        """Dedicated WhatsApp webhook auth token, decoupled from the Evolution
        admin key (CWE-598).

        Evolution API only supports the token as a URL query parameter (not a
        header), so it can leak into reverse-proxy/access logs. Deriving it from
        session_secret via one-way HMAC means a leaked webhook URL grants at
        most webhook spoofing — never the Evolution admin key or session_secret.
        """
        return hmac.new(self.session_secret.encode(), b"whatsapp-webhook", hashlib.sha256).hexdigest()

    # Niles API authentication
    niles_api_key: str = Field(
        default_factory=lambda: secrets.token_urlsafe(32),
    )

    # Session signing secret (separate from API key for security)
    session_secret: str = Field(
        default_factory=lambda: secrets.token_urlsafe(64),
    )

    # Base URL for OAuth redirect URI (e.g. https://niles.example.ts.net)
    # If empty, derived from request headers (less secure)
    base_url: str = ""

    # Timezone (used by CalDAV sync and calendar actions)
    timezone: str = "Europe/Vienna"

    # Phone normalization: default country code (without +) for local numbers
    phone_country_code: str = "43"  # Austria

    # Weather (configured via Settings UI, stored as strings for env-var pass-through)
    weather_latitude: str = ""
    weather_longitude: str = ""
    weather_location_name: str = ""

    # Features
    feature_whatsapp_send_others: bool = True

    # CardDAV (configured via Settings UI)
    carddav_url: str = ""
    carddav_user: str = ""
    carddav_password: str = ""

    # CalDAV (mailbox.org)
    caldav_url: str = ""
    caldav_user: str = ""
    caldav_password: str = ""
    caldav_calendars: str = ""  # Comma-separated collection hrefs, empty = all

    # Google OAuth (optional -- Web-UI login)
    google_client_id: str = ""
    google_client_secret: str = ""
    google_allowed_emails: str = ""  # Comma-separated, empty = all allowed

    # Vikunja (Todo/Task Management) — tokens are per-user (auto-provisioned)
    vikunja_api_url: str = ""
    # Public URL for Vikunja web UI (shown as nav link, e.g. https://vikunja.niles.example.ts.net)
    vikunja_public_url: str = ""

    # Signal (signal-cli-rest-api)
    signal_api_url: str = "http://signal_api:8080"
    signal_phone_number: str = ""  # e.g. +435000000000
    feature_signal_send_others: bool = False
    feature_signal: bool = False

    # Trusted reverse proxy CIDR for X-Forwarded-For (e.g. "172.18.0.0/16")
    # Empty = disabled; rate limiter uses direct connection IP.
    trusted_proxy: str = ""

    # Web Search (Brave)
    feature_search: bool = False
    brave_search_api_key: SecretStr = SecretStr("")

    # Notion RAG (Knowledge Base)
    notion_token: str = ""
    notion_sync_interval: int = 30  # minutes between syncs
    notion_embedding_model: str = "nomic-embed-text-v2-moe"
    notion_chunk_size: int = 600  # characters per chunk
    notion_chunk_overlap: int = 100  # overlap between chunks
    notion_similarity_threshold: float = 0.3  # minimum cosine similarity
    notion_summary_model: str = ""  # empty = use llm_model
    notion_summary_max_input: int = 4000  # max chars sent to LLM for summarization
    notion_summary_max_tokens: int = 200  # max LLM output tokens for summary
    feature_notion: bool = False

    # Credential encryption (column-level, Fernet AES-128-CBC + HMAC)
    # REQUIRED by default. App refuses to start without it.
    # Generate: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    credential_encryption_key: str = ""

    # Set to true to allow starting without CREDENTIAL_ENCRYPTION_KEY (dev only)
    credential_encryption_optional: bool = False

    # LLM Tracing (Langfuse, opt-in — requires langfuse package)
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    # Error tracking (opt-in)
    sentry_dsn: str = ""
    sentry_traces_sample_rate: float = 0.1

    # Conversation history pruning
    history_retention_days: int = 90

    # Briefing / Digest
    feature_briefing_daily: bool = False
    feature_briefing_weekly: bool = False
    briefing_daily_time: str = "07:30"  # HH:MM, Mo-Fr
    briefing_weekly_time: str = "07:15"  # HH:MM, Montag
    briefing_channel: str = "whatsapp"  # whatsapp | signal | both

    @model_validator(mode="after")
    def _enforce_production_encryption_key(self) -> "Settings":
        """CREDENTIAL_ENCRYPTION_KEY is required unless explicitly opted out."""
        if not self.credential_encryption_optional and not self.credential_encryption_key:
            raise ValueError(
                "CREDENTIAL_ENCRYPTION_KEY is required "
                "(set CREDENTIAL_ENCRYPTION_OPTIONAL=true for development). "
                'Generate: python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            )
        return self

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }


def require_search_key(settings: Settings) -> str:
    key = settings.brave_search_api_key.get_secret_value().strip()
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("Für die Websuche muss BRAVE_SEARCH_API_KEY in der Umgebung gesetzt sein.")
    return key


def apply_overrides(settings: Settings, overrides: dict) -> Settings:
    """Apply runtime overrides, returning a new Settings instance via model_copy."""
    valid = {k: v for k, v in overrides.items() if hasattr(settings, k)}
    if not valid:
        return settings
    for k in valid:
        logger.debug("Applied setting override: %s", k)
    return settings.model_copy(update=valid)
