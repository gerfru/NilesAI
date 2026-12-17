"""Tests for SignalSetupAction."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from niles.actions.signal_setup import SignalSetupAction
from niles.config import Settings


def _make_settings(**overrides):
    defaults = dict(
        _env_file=None,
        postgres_password="test",
        evolution_api_key="test",
        signal_api_url="http://signal:8080",
        signal_phone_number="",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _make_action(signal_action=None, settings_store=None):
    return SignalSetupAction(
        signal_action or AsyncMock(),
        settings_store=settings_store or AsyncMock(),
    )


# ---------------------------------------------------------------------------
# get_status
# ---------------------------------------------------------------------------


class TestGetStatus:
    async def test_known_phone_returns_connected(self):
        settings = _make_settings(signal_phone_number="+435000000000")
        action = _make_action()
        action.signal_action.get_accounts.return_value = [settings.signal_phone_number]

        ctx = await action.get_status(settings)

        assert ctx["signal_status"] == "connected"
        assert ctx["signal_phone"] == "+435000000000"

    @pytest.mark.parametrize("accounts,status", [(None, "unavailable"), ([], "missing"), (["+43234"], "missing")])
    async def test_saved_number_requires_confirmation(self, accounts, status):
        action = _make_action()
        action.signal_action.get_accounts.return_value = accounts
        ctx = await action.get_status(_make_settings(signal_phone_number="+43123"))
        assert ctx["signal_status"] == status
        action.settings_store.set.assert_not_called()

    async def test_ambiguous_accounts_not_auto_selected(self):
        action = _make_action()
        action.signal_action.get_accounts.return_value = ["+43123", "+43234"]
        assert (await action.get_status(_make_settings()))["signal_status"] == "ambiguous"
        action.settings_store.set.assert_not_called()

    async def test_disabled_returns_disconnected_no_discovery(self):
        settings = _make_settings()
        sa = AsyncMock()
        action = _make_action(signal_action=sa)

        action.disabled = True
        ctx = await action.get_status(settings)

        assert ctx["signal_status"] == "disconnected"
        assert ctx["signal_phone"] == ""
        # Should NOT call get_accounts when disabled
        sa.get_accounts.assert_not_awaited()

    async def test_auto_discovers_phone(self):
        settings = _make_settings()
        sa = AsyncMock()
        sa.get_accounts.return_value = ["+435000000000"]
        store = AsyncMock()
        action = _make_action(signal_action=sa, settings_store=store)

        ctx = await action.get_status(settings)

        assert ctx["signal_status"] == "pending"
        assert settings.signal_phone_number == ""
        assert (await action.get_status(settings))["signal_status"] == "pending"
        store.set.assert_awaited_once_with("signal_phone_number", "+435000000000")
        await action.stop_and_disconnect(settings)
        store.set_many.assert_awaited_once_with({"signal_phone_number": "", "signal_disabled": "true"})

    async def test_empty_accounts_returns_disconnected(self):
        settings = _make_settings()
        sa = AsyncMock()
        sa.get_accounts.return_value = []
        action = _make_action(signal_action=sa)

        ctx = await action.get_status(settings)

        assert ctx["signal_status"] == "disconnected"

    async def test_saved_number_becomes_active_after_restart(self):
        settings = _make_settings()
        sa = AsyncMock()
        sa.get_accounts.return_value = ["+43123"]
        action = _make_action(signal_action=sa)

        ctx = await action.get_status(settings)
        assert ctx["signal_status"] == "pending"

        known = _make_settings(signal_phone_number="+43123")
        ctx2 = await _make_action(signal_action=sa).get_status(known)
        assert ctx2["signal_status"] == "connected"


# ---------------------------------------------------------------------------
# enable_linking
# ---------------------------------------------------------------------------


class TestEnableLinking:
    async def test_deletes_disabled_flag(self):
        store = AsyncMock()
        action = _make_action(settings_store=store)

        await action.enable_linking()

        store.delete.assert_awaited_once_with("signal_disabled")


# ---------------------------------------------------------------------------
# disconnect
# ---------------------------------------------------------------------------


class TestDisconnect:
    async def test_stop_listener_and_disable_discovery_until_link(self):
        settings = _make_settings(signal_phone_number="+43123")
        action = _make_action()
        task = asyncio.create_task(asyncio.Event().wait())
        action.listener = task
        await action.stop_and_disconnect(settings)
        assert task.cancelled() and action.listener is None
        assert not settings.signal_phone_number and not action.signal_action.phone
        assert (await action.get_status(settings))["signal_status"] == "disconnected"
        action.signal_action.get_accounts.assert_not_awaited()
        await action.enable_linking()
        assert not action.disabled

    async def test_failed_persistence_does_not_claim_disconnect(self):
        action = _make_action()
        action.settings_store.set_many.side_effect = OSError("offline")
        settings = _make_settings(signal_phone_number="+43123")
        with pytest.raises(OSError):
            await action.stop_and_disconnect(settings)
        assert not action.disabled
        assert settings.signal_phone_number == "+43123"

    async def test_disabled_overrides_known_phone(self):
        action = _make_action()
        action.disabled = True
        ctx = await action.get_status(_make_settings(signal_phone_number="+43123"))
        assert ctx["signal_status"] == "disconnected"
