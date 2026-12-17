"""Tests for project custom-instruction injection into the system prompt."""

from niles.agent.context import _project_instructions_block


def test_empty_returns_nothing():
    assert _project_instructions_block("") == ""
    assert _project_instructions_block("   ") == ""
    assert _project_instructions_block(None) == ""


def test_nonempty_wraps_instructions():
    block = _project_instructions_block("Antworte immer auf Englisch.")
    assert "[Projekt-Instruktionen]" in block
    assert "Antworte immer auf Englisch." in block
    # Leading separator so it appends cleanly to an existing prompt.
    assert block.startswith("\n\n")


def test_strips_surrounding_whitespace():
    block = _project_instructions_block("  sei knapp  ")
    assert "sei knapp" in block
    assert "  sei knapp  " not in block
