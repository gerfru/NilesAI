# SPDX-License-Identifier: AGPL-3.0-only
"""Signal device setup and teardown for the Settings UI."""

import asyncio

from ..config import Settings
from ..settings_store import SettingsStore
from .signal import SignalAction


class SignalSetupAction:
    """Manage Signal device linking (connect/disconnect/status).

    Persist newly linked numbers without changing the active listener.
    """

    def __init__(
        self,
        signal_action: SignalAction,
        *,
        settings_store: SettingsStore,
        disabled: bool = False,
    ):
        self.signal_action = signal_action
        self.settings_store = settings_store
        self._pending_phone = ""
        self.lock = asyncio.Lock()
        self.disabled = disabled
        self.listener: asyncio.Task | None = None

    async def get_status(
        self,
        current_settings: Settings,
    ) -> dict:
        """Report a saved number as pending until startup activates it."""
        ctx: dict = {
            "signal_status": "disconnected",
            "signal_phone": "",
        }

        if self.disabled:
            return ctx
        phone = current_settings.signal_phone_number or self._pending_phone
        ctx["signal_phone"] = phone
        accounts = await self.signal_action.get_accounts()
        if accounts is None:
            ctx["signal_status"] = "unavailable"
        elif phone:
            if phone not in accounts:
                ctx["signal_status"] = "missing"
            else:
                ctx["signal_status"] = "connected" if current_settings.signal_phone_number else "pending"
        elif len(accounts) > 1:
            ctx["signal_status"] = "ambiguous"
        elif accounts:
            phone = accounts[0]
            await self.settings_store.set("signal_phone_number", phone)
            self._pending_phone = phone
            ctx["signal_status"] = "pending"
            ctx["signal_phone"] = phone

        return ctx

    async def enable_linking(self) -> None:
        """Allow discovery again only after persistence succeeded."""
        await self.settings_store.delete("signal_disabled")
        self.disabled = False

    async def stop_and_disconnect(self, settings: Settings) -> None:
        """Disable Niles locally. Device removal belongs to the primary Signal app."""
        await self.settings_store.set_many({"signal_phone_number": "", "signal_disabled": "true"})
        if self.listener and not self.listener.done():
            self.listener.cancel()
            await asyncio.gather(self.listener, return_exceptions=True)
        self.listener = None
        self.disabled = True
        settings.signal_phone_number = ""
        self.signal_action.phone = ""
        self._pending_phone = ""
