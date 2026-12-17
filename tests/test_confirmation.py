"""Tests for the tool confirmation pattern (prompt injection defense)."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from niles.config import Settings


def _make_settings(**overrides):
    defaults = dict(
        _env_file=None,
        postgres_password="test",
        evolution_api_key="test-api-key",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _make_context_builder(**overrides):
    """Create a ContextBuilder with minimal mocks."""
    from niles.agent.context import ContextBuilder

    defaults = dict(
        config=_make_settings(),
        contacts=AsyncMock(),
        whatsapp=AsyncMock(),
        memory=AsyncMock(),
        history=AsyncMock(),
        base_prompt="test prompt",
    )
    defaults.update(overrides)
    return ContextBuilder(**defaults)


class TestHandleConfirmation:
    """Test the confirmation flow in ContextBuilder."""

    async def test_no_pending_returns_none(self):
        ctx = _make_context_builder()
        result = await ctx.handle_confirmation("chat-1", "ja")
        assert result is None

    async def test_accept_executes_whatsapp(self):
        ctx = _make_context_builder()
        ctx.whatsapp.send_message.return_value = {"status": "sent"}
        ctx._pending_confirmations["chat-1"] = {
            "action": "send_whatsapp",
            "params": {"to": "436601234", "text": "Hello", "instance": None},
            "display": "WhatsApp an Max: Hello",
            "expires_at": time.monotonic() + 300,
        }
        result = await ctx.handle_confirmation("chat-1", "ja")
        assert "gesendet" in result
        ctx.whatsapp.send_message.assert_called_once_with(to="436601234", text="Hello", instance=None)
        assert "chat-1" not in ctx._pending_confirmations

    async def test_accept_yes_also_works(self):
        ctx = _make_context_builder()
        ctx.whatsapp.send_message.return_value = {"status": "sent"}
        ctx._pending_confirmations["chat-1"] = {
            "action": "send_whatsapp",
            "params": {"to": "436601234", "text": "Hi", "instance": None},
            "display": "test",
            "expires_at": time.monotonic() + 300,
        }
        result = await ctx.handle_confirmation("chat-1", "yes")
        assert "gesendet" in result

    async def test_reject_cancels(self):
        ctx = _make_context_builder()
        ctx._pending_confirmations["chat-1"] = {
            "action": "send_whatsapp",
            "params": {"to": "436601234", "text": "Hi", "instance": None},
            "display": "test",
            "expires_at": time.monotonic() + 300,
        }
        result = await ctx.handle_confirmation("chat-1", "nein")
        assert result == "Aktion abgebrochen."
        assert "chat-1" not in ctx._pending_confirmations

    async def test_reject_no_also_works(self):
        ctx = _make_context_builder()
        ctx._pending_confirmations["chat-1"] = {
            "action": "send_whatsapp",
            "params": {"to": "1234", "text": "X", "instance": None},
            "display": "test",
            "expires_at": time.monotonic() + 300,
        }
        result = await ctx.handle_confirmation("chat-1", "no")
        assert result == "Aktion abgebrochen."

    async def test_expired_acceptance_does_not_fall_through_to_model(self):
        ctx = _make_context_builder()
        ctx._pending_confirmations["chat-1"] = {
            "action": "send_whatsapp",
            "params": {"to": "1234", "text": "X", "instance": None},
            "display": "test",
            "expires_at": time.monotonic() - 1,  # already expired
        }
        result = await ctx.handle_confirmation("chat-1", "ja")
        assert "abgelaufen" in result
        ctx.whatsapp.send_message.assert_not_awaited()
        assert "chat-1" not in ctx._pending_confirmations

    async def test_unrecognized_input_clears_and_returns_none(self):
        ctx = _make_context_builder()
        ctx._pending_confirmations["chat-1"] = {
            "action": "send_whatsapp",
            "params": {"to": "1234", "text": "X", "instance": None},
            "display": "test",
            "expires_at": time.monotonic() + 300,
        }
        result = await ctx.handle_confirmation("chat-1", "Was meinst du?")
        assert result is None
        assert "chat-1" not in ctx._pending_confirmations

    async def test_signal_confirmation(self):
        signal_mock = AsyncMock()
        signal_mock.send_message.return_value = {"status": "sent"}
        # Sending to others must be enabled — the same gate is re-applied at replay.
        ctx = _make_context_builder(
            signal=signal_mock,
            config=_make_settings(feature_signal_send_others=True),
        )
        ctx._pending_confirmations["chat-1"] = {
            "action": "send_signal",
            "params": {"to": "+436601234", "text": "Signal msg"},
            "display": "Signal an Max",
            "expires_at": time.monotonic() + 300,
        }
        result = await ctx.handle_confirmation("chat-1", "ok")
        assert "gesendet" in result

    async def test_replay_re_applies_feature_gate(self):
        """Security (W12): the send-others gate is re-checked at confirmation
        replay, so a flag disabled after confirming blocks the send."""
        ctx = _make_context_builder(config=_make_settings(feature_whatsapp_send_others=False))
        ctx._pending_confirmations["chat-1"] = {
            "action": "send_whatsapp",
            "params": {"to": "436601234", "text": "Hi", "instance": None},
            "display": "x",
            "expires_at": time.monotonic() + 300,
        }
        result = await ctx.handle_confirmation("chat-1", "ja")
        assert "Fehler beim Senden" in result
        ctx.whatsapp.send_message.assert_not_called()

    async def test_create_event_confirmation(self):
        cal_mgr = AsyncMock()
        cal_mgr.create_event.return_value = {"status": "created"}
        ctx = _make_context_builder(calendar_manager=cal_mgr)
        ctx._pending_confirmations["chat-1"] = {
            "action": "create_event",
            "params": {
                "source": {"id": 1, "name": "Test"},
                "summary": "Meeting",
                "dtstart_str": "2026-06-10T14:00",
                "dtend_str": None,
                "description": "",
                "location": "",
            },
            "display": "Termin: Meeting am 2026-06-10T14:00",
            "expires_at": time.monotonic() + 300,
        }
        result = await ctx.handle_confirmation("chat-1", "j")
        assert "erstellt" in result


class TestSendWhatsAppConfirmation:
    """Test that send_whatsapp returns confirmation instead of sending."""

    @pytest.fixture
    def ctx(self):
        from niles.agent.tools import ToolContext

        return ToolContext(
            config=_make_settings(feature_whatsapp_send_others=True),
            contacts=AsyncMock(),
            whatsapp=AsyncMock(),
            signal=None,
            signal_store=None,
            memory=AsyncMock(),
            calendar=None,
            calendar_manager=None,
            vikunja_store=None,
            wa_store=None,
            mcp=None,
            resolve_contact_phone=AsyncMock(return_value=("436601234", None)),
            resolve_wa_instance=AsyncMock(return_value=None),
            resolve_vikunja=AsyncMock(return_value=None),
            get_own_phone_number=AsyncMock(return_value="436609999"),
            pending_phone_choices={},
            pending_confirmations={},
        )

    async def test_sends_to_others_returns_confirm(self, ctx):
        from niles.agent.tools.whatsapp import handle_send_whatsapp

        result = await handle_send_whatsapp({"to": "436601234", "text": "Hello"}, "chat-1", ctx)
        assert "confirm" in result
        assert "chat-1" in ctx.pending_confirmations
        assert ctx.pending_confirmations["chat-1"]["action"] == "send_whatsapp"

    async def test_sends_to_self_requires_confirmation(self, ctx):
        from niles.agent.tools.whatsapp import handle_send_whatsapp

        # Own number matches
        ctx.get_own_phone_number = AsyncMock(return_value="436601234")
        result = await handle_send_whatsapp({"to": "436601234", "text": "Note to self"}, "chat-1", ctx)
        assert "confirm" in result
        assert ctx.pending_confirmations["chat-1"]["action"] == "send_whatsapp"
        ctx.whatsapp.send_message.assert_not_awaited()


class TestSendSignalConfirmation:
    """Test that send_signal returns confirmation instead of sending."""

    @pytest.mark.parametrize("to", ["+436601234", "+436609999"])
    async def test_send_requires_confirmation(self, to):
        from niles.agent.tools import ToolContext
        from niles.agent.tools.signal import handle_send_signal

        ctx = ToolContext(
            config=_make_settings(
                feature_signal_send_others=to != "+436609999",
                signal_phone_number="+436609999",
            ),
            contacts=AsyncMock(),
            whatsapp=AsyncMock(),
            signal=AsyncMock(),
            signal_store=None,
            memory=AsyncMock(),
            calendar=None,
            calendar_manager=None,
            vikunja_store=None,
            wa_store=None,
            mcp=None,
            resolve_contact_phone=AsyncMock(return_value=(to.lstrip("+"), None)),
            resolve_wa_instance=AsyncMock(return_value=None),
            resolve_vikunja=AsyncMock(return_value=None),
            get_own_phone_number=AsyncMock(return_value=None),
            pending_phone_choices={},
            pending_confirmations={},
        )
        result = await handle_send_signal({"to": to, "text": "Hello via Signal"}, "chat-1", ctx)
        assert "confirm" in result
        assert ctx.pending_confirmations["chat-1"]["action"] == "send_signal"
        ctx.signal.send_message.assert_not_awaited()
        builder = _make_context_builder(config=ctx.config, signal=ctx.signal)
        builder._pending_confirmations = ctx.pending_confirmations
        ctx.config.signal_phone_number = ""
        assert "Verbindung" in await builder.handle_confirmation("chat-1", "ja")
        ctx.signal.send_message.assert_not_awaited()


async def test_remember_confirmation_requires_same_owner_and_unchanged_value():
    from niles.agent.tools.memory import handle_remember

    memory = AsyncMock()
    memory.get_with_presence.return_value = (True, "old")
    tool_ctx = SimpleNamespace(user_id=42, memory=memory, pending_confirmations={})
    result = await handle_remember({"key": "city", "value": "new"}, "web-chat-1", tool_ctx)
    assert "Bisher: old" in result["confirm"]
    assert "Neu: new" in result["confirm"]
    memory.set_if_unchanged.assert_not_awaited()

    chats = AsyncMock()
    chats.active_owner.return_value = 42
    builder = _make_context_builder(memory=memory, chat_store=chats)
    builder._pending_confirmations = tool_ctx.pending_confirmations
    memory.set_if_unchanged.return_value = False
    assert "geändert" in await builder.handle_confirmation("web-chat-1", "ja")
    memory.set_if_unchanged.assert_awaited_once_with(42, "city", "new", True, "old")
    assert await builder.handle_confirmation("web-chat-1", "ja") is None

    await handle_remember({"key": "city", "value": "new"}, "web-chat-1", tool_ctx)
    chats.active_owner.return_value = None
    memory.set_if_unchanged.reset_mock()
    assert "Benutzerzuordnung" in await builder.handle_confirmation("web-chat-1", "ja")
    memory.set_if_unchanged.assert_not_awaited()


async def test_create_task_waits_for_confirmation_and_rechecks_credentials():
    from niles.agent.tools.tasks import handle_create_task

    action = AsyncMock()
    tool_ctx = SimpleNamespace(user_id=None, resolve_vikunja=AsyncMock(return_value=action), pending_confirmations={})
    result = await handle_create_task({"title": "Test"}, "chat-1", tool_ctx)
    assert "Test" in result["confirm"]
    action.create_task.assert_not_awaited()
    builder = _make_context_builder()
    builder.resolve_vikunja_tasks = AsyncMock(return_value=None)
    builder._pending_confirmations = tool_ctx.pending_confirmations
    assert "nicht konfiguriert" in await builder.handle_confirmation("chat-1", "ja")
    action.create_task.assert_not_awaited()


async def test_create_task_runs_only_once_after_confirmation():
    from niles.agent.tools.tasks import handle_create_task

    action = AsyncMock()
    action.create_task.return_value = {"created": True, "title": "Test"}
    tool_ctx = SimpleNamespace(user_id=None, resolve_vikunja=AsyncMock(return_value=action), pending_confirmations={})
    await handle_create_task({"title": "Test"}, "chat-1", tool_ctx)
    builder = _make_context_builder()
    builder.resolve_vikunja_tasks = AsyncMock(return_value=action)
    builder._pending_confirmations = tool_ctx.pending_confirmations
    assert "erstellt" in await builder.handle_confirmation("chat-1", "ja")
    assert await builder.handle_confirmation("chat-1", "ja") is None
    action.create_task.assert_awaited_once()


async def test_new_web_chat_identity_requires_active_owner():
    chats = AsyncMock()
    chats.active_owner.side_effect = [42, None]
    builder = _make_context_builder(chat_store=chats)
    assert await builder.resolve_user_id("web-chat-123") == 42
    assert await builder.resolve_user_id("web-chat-123") is None
    chats.active_owner.assert_awaited_with("web-chat-123")


async def test_confirmation_does_not_run_if_chat_owner_changes():
    chats = AsyncMock()
    chats.active_owner.return_value = 43
    builder = _make_context_builder(chat_store=chats)
    builder._pending_confirmations["web-chat-123"] = {
        "action": "create_task",
        "owner_id": 42,
        "params": {"title": "Test"},
        "expires_at": time.monotonic() + 300,
    }
    builder.resolve_vikunja_tasks = AsyncMock()
    assert "Benutzerzuordnung" in await builder.handle_confirmation("web-chat-123", "ja")
    builder.resolve_vikunja_tasks.assert_not_awaited()


async def test_phone_choice_requires_confirmation_and_rechecks_policy():
    builder = _make_context_builder(config=_make_settings(feature_whatsapp_send_others=True))
    builder._pending_phone_choices["chat-1"] = {
        "phones": [{"number": "436601234"}],
        "contact_name": "Max",
        "text": "Hallo",
        "expires_at": time.monotonic() + 300,
    }
    assert "Antworte mit ja oder nein" in await builder.handle_phone_choice("chat-1", "1")
    builder.whatsapp.send_message.assert_not_awaited()
    builder.config.feature_whatsapp_send_others = False
    assert "Fehler beim Senden" in await builder.handle_confirmation("chat-1", "ja")
    builder.whatsapp.send_message.assert_not_awaited()
