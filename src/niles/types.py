# SPDX-License-Identifier: AGPL-3.0-only
"""Shared type definitions for Niles Core.

Provides TypedDicts for store return types and a typed Protocol for Signal
so mypy can verify attribute access without runtime overhead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, NotRequired, Protocol, TypedDict

if TYPE_CHECKING:
    from niles.actions.signal import SignalAction
    from niles.agent.core import NilesAgent
    from niles.config import Settings
    from niles.signal_store import SignalMessageStore


# ---------------------------------------------------------------------------
# Store return TypedDicts
# ---------------------------------------------------------------------------


class MemoryEntry(TypedDict):
    """Single memory entry returned by MemoryStore.search / list_all."""

    key: str
    value: Any


class UserInfo(TypedDict):
    """Core user record returned by most UserStore methods."""

    id: int
    email: str
    display_name: str
    avatar_url: str | None
    is_admin: bool


class UserWithHash(UserInfo):
    """Extended user record with password hash (UserStore.get_with_hash)."""

    password_hash: str
    auth_method: str


class UserListItem(TypedDict):
    """User record for admin list views (UserStore.list_all)."""

    id: int
    email: str
    display_name: str
    auth_method: str
    is_admin: bool
    is_active: bool
    created_at: Any  # datetime
    last_login: Any  # datetime | None


class ContactPhone(TypedDict):
    """Single phone entry within a contact."""

    type: str
    number: str


class ContactInfo(TypedDict):
    """Contact record returned by ContactsAction.find_by_name."""

    full_name: str
    phone: str | None
    phones: list[ContactPhone]
    email: str | None


class WhatsAppSession(TypedDict):
    """WhatsApp session record."""

    user_id: int
    instance_name: str
    phone_number: str | None
    status: str


class VikunjaCredentials(TypedDict):
    """Vikunja credential record."""

    user_id: int
    api_token: str
    api_url: str
    password_synced: bool


class SignalMessage(TypedDict):
    """Single Signal message record."""

    from_me: bool
    text: str
    timestamp: int
    phone: str


class AnswerSource(TypedDict):
    kind: Literal["web", "notion"]
    title: str
    url: str


class ConversationMessage(TypedDict):
    """Single conversation history message."""

    role: str
    content: str
    timestamp: str
    sources: NotRequired[list[AnswerSource]]


class ChatInfo(TypedDict):
    """Named conversation thread returned by ChatStore."""

    id: str  # UUID
    chat_id: str  # key used in conversations.chat_id
    project_id: str | None
    title: str
    updated_at: Any  # datetime


class ProjectInfo(TypedDict):
    """Project (chat group with custom instructions) returned by ProjectStore."""

    id: str  # UUID
    name: str
    instructions: str
    chat_count: int
    is_pinned: bool
    updated_at: Any  # datetime


# ---------------------------------------------------------------------------
# Signal listener
# ---------------------------------------------------------------------------


class SignalContext(Protocol):
    """Startup dependencies used by the Signal listener."""

    settings: Settings
    agent: NilesAgent
    signal_action: SignalAction | None
    signal_store: SignalMessageStore | None
