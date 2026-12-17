# SPDX-License-Identifier: AGPL-3.0-only
"""FastAPI dependency providers for web routes.

Replaces the `request.app.state.*` service-locator pattern with declared
`Depends()` injection. Providers read from the typed StartupContext
(`app.state.ctx`), so handlers state their dependencies in their signature and
tests inject fakes directly instead of mocking a fat app.state.
"""

from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, Request

from ...actions.notion_jobs import NotionSetupAction
from ...actions.settings import SettingsAction
from ...actions.signal import SignalAction
from ...actions.signal_setup import SignalSetupAction
from ...actions.vikunja_setup import VikunjaSetupAction
from ...agent.core import NilesAgent
from ...config import Settings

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


ActiveSettings = Annotated[Settings, Depends(get_settings)]
SettingsService = Annotated[SettingsAction, Depends(get_settings_action)]
Agent = Annotated[NilesAgent, Depends(get_agent)]
NotionSetup = Annotated[NotionSetupAction, Depends(get_notion_setup)]
SignalSetup = Annotated[SignalSetupAction | None, Depends(get_signal_setup)]
SignalService = Annotated[SignalAction | None, Depends(get_signal_action)]


def get_vikunja_setup(request: Request) -> VikunjaSetupAction | None:
    """Provide the VikunjaSetupAction (or None if Vikunja is not configured)."""
    ctx = getattr(request.app.state, "ctx", None)
    if ctx is not None:
        return ctx.vikunja_setup_action
    return getattr(request.app.state, "vikunja_setup_action", None)
