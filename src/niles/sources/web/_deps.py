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

import httpx
from fastapi import Depends, Request
from itsdangerous import URLSafeTimedSerializer

from ...actions.admin import AdminAction
from ...actions.contacts import ContactsAction
from ...actions.notion_jobs import NotionSetupAction
from ...actions.settings import SettingsAction
from ...actions.signal import SignalAction
from ...actions.signal_setup import SignalSetupAction
from ...actions.today import TodayOverview
from ...actions.vikunja_setup import VikunjaSetupAction
from ...actions.weather import WeatherAction
from ...actions.whatsapp import WhatsAppAction
from ...actions.whatsapp_setup import WhatsAppSetupAction
from ...agent.core import NilesAgent
from ...chat_store import ChatStore
from ...config import Settings
from ...jobs.briefing import BriefingDelivery
from ...memory.history import ConversationHistory
from ...project_store import ProjectStore
from ...sync.caldav import CalDAVSync
from ...sync.carddav_manager import CardDAVSourceManager
from ...sync.manager import CalendarSourceManager
from ...user_store import UserStore
from ...vikunja_provisioning import VikunjaProvisioner
from ...whatsapp_store import WhatsAppSessionStore

if TYPE_CHECKING:
    import asyncpg

    from ...startup import StartupContext


def _ctx(request: Request) -> "StartupContext":
    return request.app.state.ctx


async def get_settings(request: Request) -> Settings:
    return _ctx(request).settings


async def get_pool(request: Request) -> "asyncpg.Pool":
    return _ctx(request).pool


async def get_users(request: Request) -> UserStore:
    return _ctx(request).user_store


async def get_admin(request: Request) -> AdminAction:
    return _ctx(request).admin_action


async def get_google_client(request: Request) -> httpx.AsyncClient:
    return _ctx(request).http_clients.google_oauth


async def get_general_client(request: Request) -> httpx.AsyncClient:
    return _ctx(request).http_clients.general


async def get_provisioner(request: Request) -> VikunjaProvisioner | None:
    return _ctx(request).vikunja_provisioner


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
Users = Annotated[UserStore, Depends(get_users)]
Admin = Annotated[AdminAction, Depends(get_admin)]
GoogleClient = Annotated[httpx.AsyncClient, Depends(get_google_client)]
GeneralClient = Annotated[httpx.AsyncClient, Depends(get_general_client)]
Provisioner = Annotated[VikunjaProvisioner | None, Depends(get_provisioner)]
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
class SessionAuth:
    serializer: URLSafeTimedSerializer
    users: UserStore


async def get_session_auth(settings: ActiveSettings, users: Users) -> SessionAuth:
    return SessionAuth(URLSafeTimedSerializer(settings.session_secret), users)


SessionDep = Annotated[SessionAuth, Depends(get_session_auth)]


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


async def get_vikunja_setup(request: Request) -> VikunjaSetupAction | None:
    return _ctx(request).vikunja_setup_action


async def get_whatsapp_setup(request: Request) -> WhatsAppSetupAction | None:
    return _ctx(request).wa_setup_action


async def get_weather(request: Request) -> WeatherAction:
    return _ctx(request).weather_action


async def get_briefing(request: Request) -> BriefingDelivery:
    return _ctx(request).briefing


async def get_contacts(request: Request) -> ContactsAction:
    return _ctx(request).contacts_action


async def get_carddav(request: Request) -> CardDAVSourceManager:
    return _ctx(request).carddav_manager


async def get_caldav(request: Request) -> CalDAVSync | None:
    return _ctx(request).caldav_sync


async def get_calendar(request: Request) -> CalendarSourceManager | None:
    return _ctx(request).calendar_manager


WhatsAppSetup = Annotated[WhatsAppSetupAction | None, Depends(get_whatsapp_setup)]
Weather = Annotated[WeatherAction, Depends(get_weather)]
Briefing = Annotated[BriefingDelivery, Depends(get_briefing)]
Contacts = Annotated[ContactsAction, Depends(get_contacts)]
CardDAV = Annotated[CardDAVSourceManager, Depends(get_carddav)]
CalDAV = Annotated[CalDAVSync | None, Depends(get_caldav)]
Calendar = Annotated[CalendarSourceManager | None, Depends(get_calendar)]


async def get_today(briefing: Briefing, client: GeneralClient, settings: ActiveSettings) -> TodayOverview:
    generator = briefing.briefing_generator
    return TodayOverview(generator.store, generator.vikunja_store, client, settings.timezone, settings.vikunja_api_url)


Today = Annotated[TodayOverview, Depends(get_today)]
