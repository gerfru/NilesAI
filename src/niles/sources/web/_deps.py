# SPDX-License-Identifier: AGPL-3.0-only
"""FastAPI dependency providers for web routes.

Replaces the `request.app.state.*` service-locator pattern with declared
`Depends()` injection. Providers read from the typed StartupContext
(`app.state.ctx`), so handlers state their dependencies in their signature and
tests inject fakes directly instead of mocking a fat app.state.
"""

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, Request

from ...actions.notion_jobs import NotionSetupAction
from ...actions.settings import SettingsAction
from ...actions.signal import SignalAction
from ...actions.signal_setup import SignalSetupAction
from ...actions.vikunja_setup import VikunjaSetupAction
from ...actions.whatsapp import WhatsAppAction
from ...agent.core import NilesAgent
from ...chat_store import ChatStore
from ...config import Settings
from ...memory.history import ConversationHistory
from ...project_store import ProjectStore
from ...whatsapp_store import WhatsAppSessionStore

if TYPE_CHECKING:
    from ...startup import StartupContext


def _ctx(request: Request) -> "StartupContext":
    return request.app.state.ctx


async def get_settings(request: Request) -> Settings:
    return _ctx(request).settings


async def get_settings_action(request: Request) -> SettingsAction:
    return _ctx(request).settings_action


async def get_agent(request: Request) -> NilesAgent:
    return _ctx(request).agent


async def get_notion_setup(request: Request) -> NotionSetupAction:
    return _ctx(request).notion_setup


async def get_signal_setup(request: Request) -> SignalSetupAction | None:
    return _ctx(request).signal_setup_action


async def get_signal_action(request: Request) -> SignalAction | None:
    return _ctx(request).signal_action


async def get_chats(request: Request) -> ChatStore:
    return _ctx(request).chat_store


async def get_projects(request: Request) -> ProjectStore:
    return _ctx(request).project_store


async def get_history(request: Request) -> ConversationHistory:
    return _ctx(request).history


async def get_whatsapp_sessions(request: Request) -> WhatsAppSessionStore:
    return _ctx(request).wa_store


async def get_whatsapp_action(request: Request) -> WhatsAppAction:
    return _ctx(request).whatsapp_action


async def get_shutdown_event(request: Request) -> asyncio.Event:
    return _ctx(request).shutdown_event


ActiveSettings = Annotated[Settings, Depends(get_settings)]
SettingsService = Annotated[SettingsAction, Depends(get_settings_action)]
Agent = Annotated[NilesAgent, Depends(get_agent)]
NotionSetup = Annotated[NotionSetupAction, Depends(get_notion_setup)]
SignalSetup = Annotated[SignalSetupAction | None, Depends(get_signal_setup)]
SignalService = Annotated[SignalAction | None, Depends(get_signal_action)]
Chats = Annotated[ChatStore, Depends(get_chats)]
Projects = Annotated[ProjectStore, Depends(get_projects)]
History = Annotated[ConversationHistory, Depends(get_history)]
WhatsAppSessions = Annotated[WhatsAppSessionStore, Depends(get_whatsapp_sessions)]
WhatsAppService = Annotated[WhatsAppAction, Depends(get_whatsapp_action)]
ShutdownEvent = Annotated[asyncio.Event, Depends(get_shutdown_event)]


@dataclass(frozen=True)
class Workspace:
    """Inputs shared by chat and project navigation."""

    chats: ChatStore
    projects: ProjectStore
    settings: Settings
    notion_available: bool


async def get_workspace(chats: Chats, projects: Projects, settings: ActiveSettings, agent: Agent) -> Workspace:
    return Workspace(chats, projects, settings, bool(agent.notion_retriever))


WorkspaceDep = Annotated[Workspace, Depends(get_workspace)]


def get_vikunja_setup(request: Request) -> VikunjaSetupAction | None:
    """Provide the VikunjaSetupAction (or None if Vikunja is not configured)."""
    ctx = getattr(request.app.state, "ctx", None)
    if ctx is not None:
        return ctx.vikunja_setup_action
    return getattr(request.app.state, "vikunja_setup_action", None)
