"""Regression guard for #15218 — external memory sync must skip interrupted turns.

Before this fix, ``run_conversation`` called
``memory_manager.sync_all(original_user_message, final_response)`` at the
end of every turn where both args were present.  That gate didn't check
the ``interrupted`` flag, so an external memory backend received partial
assistant output, aborted tool chains, or mid-stream resets as durable
conversational truth.  Downstream recall then treated that not-yet-real
state as if the user had seen it complete.

The fix is ``AIAgent._sync_external_memory_for_turn`` — a small helper
that replaces the inline block and returns early when ``interrupted``
is True (regardless of whether ``final_response`` and
``original_user_message`` happen to be populated).

These tests exercise the helper directly on a bare ``AIAgent`` built
via ``__new__`` so the full ``run_conversation`` machinery isn't needed
— the method is pure logic and three state arguments.
"""
from unittest.mock import MagicMock

import pytest

from session_rules.display_kinds import PRESENTATION_KEY, USER_PRESENTATION


def _bare_agent():
    """Build an ``AIAgent`` with only the attributes
    ``_sync_external_memory_for_turn`` touches — matches the bare-agent
    pattern used across ``tests/agent/test_interrupt_propagation.py``.
    """
    from run_agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    agent._memory_manager = MagicMock()
    # session_id is now propagated into sync_all / queue_prefetch_all so
    # providers that cache per-session state can update it mid-process
    # (see #6672).
    agent.session_id = "test_session_001"
    return agent


class TestSyncExternalMemoryForTurn:
    # --- Interrupt guard (the #15218 fix) -------------------------------

    def test_interrupted_turn_does_not_sync(self):
        """The whole point of #15218: even with a final_response and a
        user message, an interrupted turn must NOT reach the memory
        backend."""
        agent = _bare_agent()
        agent._sync_external_memory_for_turn(
            original_user_message="What time is it?",
            final_response="It is 3pm.",  # looks complete — but partial
            interrupted=True,
        )
        agent._memory_manager.sync_all.assert_not_called()
        agent._memory_manager.queue_prefetch_all.assert_not_called()

    # --- Per-turn author (stashed by build_turn_context) -----------------

    def test_stashed_bot_author_reaches_sync_all(self):
        agent = _bare_agent()
        agent._turn_author = {"id": "bot:alpha", "name": "Alpha", "is_bot": True}

        agent._sync_external_memory_for_turn(
            original_user_message="Message from Alpha: status?", final_response="All green.", interrupted=False,
        )

        kwargs = agent._memory_manager.sync_all.call_args.kwargs
        assert kwargs["turn_author"] == {"id": "bot:alpha", "name": "Alpha", "is_bot": True}
        assert kwargs["session_id"] == "test_session_001"


_OWNER = {"id": "uid:1000", "name": "Carlos", "is_bot": False}


class TestInjectedNoticeAuthor:
    """The gateway names the chat owner on every turn, so a provider stores an injected notice as the human's words."""

    @staticmethod
    def _sync(author, **row):
        agent = _bare_agent()
        agent._turn_author = author
        agent._current_turn_staged = {"role": "user", "content": "text", **row}
        agent._sync_external_memory_for_turn(
            original_user_message="Background process finished", final_response="Tests passed.", interrupted=False,
        )
        assert agent._turn_author is author  # the bot-to-bot chain reads it and must not count a notice
        call = agent._memory_manager.sync_all.call_args
        assert call.args == ("Background process finished", "Tests passed.")
        return call.kwargs.get("turn_author")

    @pytest.mark.parametrize("author", [None, _OWNER])
    @pytest.mark.parametrize("kind", ["internal_notification", "process_complete", "async_delegation_complete"])
    def test_notice_is_synced_as_hermes(self, kind, author):
        assert self._sync(author, display_kind=kind) == {"id": "hermes:notice", "name": "Hermes notice", "is_bot": True}

    @pytest.mark.parametrize("author", [None, _OWNER])
    @pytest.mark.parametrize("kind", [None, "steer", "model_switch"])
    def test_human_turn_keeps_its_author(self, kind, author):
        assert self._sync(author, display_kind=kind) == author

    def test_api_prompt_typed_as_notice_stays_human(self):
        row = {"display_kind": "internal_notification", "display_metadata": {PRESENTATION_KEY: USER_PRESENTATION}}
        assert self._sync(_OWNER, **row) == _OWNER

    def test_bot_author_wins_over_the_notice(self):
        bot = {"id": "bot:alpha", "name": "Alpha", "is_bot": True}
        assert self._sync(bot, display_kind="internal_notification") == bot
