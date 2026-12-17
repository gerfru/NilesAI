# SPDX-License-Identifier: AGPL-3.0-only
"""Signal device setup and teardown for the Settings UI."""

import asyncio
import logging

from ..config import Settings
from ..settings_store import SettingsStore
from .signal import SignalAction

logger = logging.getLogger(__name__)


class SignalSetupAction:
    """Manage Signal device linking (connect/disconnect/status).

    Persist newly linked numbers without changing the active listener.
    """

    def __init__(
        self,
        signal_action: SignalAction,
        *,
        settings_store: SettingsStore,
    ):
        self.signal_action = signal_action
        self.settings_store = settings_store
        self._pending_phone = ""
        self.lock = asyncio.Lock()

    async def get_status(
        self,
        current_settings: Settings,
        *,
        signal_disabled: bool = False,
    ) -> dict:
        """Report a saved number as pending until startup activates it."""
        ctx: dict = {
            "signal_status": "disconnected",
            "signal_phone": "",
        }

        if signal_disabled:
            return ctx
        if current_settings.signal_phone_number:
            ctx["signal_status"] = "connected"
            ctx["signal_phone"] = current_settings.signal_phone_number
            return ctx

        if self._pending_phone:
            ctx.update(signal_status="pending", signal_phone=self._pending_phone)
            return ctx

        # Auto-discover via signal-cli-rest-api
        accounts = await self.signal_action.get_accounts()
        if accounts:
            phone = accounts[0]
            await self.settings_store.set("signal_phone_number", phone)
            self._pending_phone = phone
            ctx["signal_status"] = "pending"
            ctx["signal_phone"] = phone

        return ctx

    async def enable_linking(self) -> None:
        """Clear the disabled flag in DB so auto-discovery works again.

        Route is responsible for also clearing ``app.state.signal_disabled``.
        """
        await self.settings_store.delete("signal_disabled")

    async def disconnect(self, phone: str) -> bool:
        """Disable locally even when the remote device cannot be unlinked."""
        self._pending_phone = phone or self._pending_phone
        await self.settings_store.set_many({"signal_phone_number": "", "signal_disabled": "true"})
        number = self._pending_phone
        self._pending_phone = ""
        if not number:
            return True
        try:
            return await self.signal_action.unlink(number)
        except (OSError, RuntimeError) as exc:
            logger.warning("Signal unlink failed: %s", type(exc).__name__)
            return False
