"""``approvals.single_query_mode`` / ``cron_mode`` / ``unattended_mode`` accept ``smart``: the guardian LLM judges a
flagged command (and execute_code) in a context where nobody can answer. APPROVE runs it; DENY and
ESCALATE block it with a handover note; nothing ever waits for a person."""

from unittest.mock import patch

import pytest

from approval import gate
from approval.context import (
    _get_cron_approval_mode, _get_single_query_approval_mode, _get_unattended_approval_mode)
from approval.gate import check_all_command_guards, check_execute_code_guard
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from gateway.session_context import reset_session_vars, set_session_vars

FLAGGED = "rm -rf /tmp/stuff"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    gate._permanent_approved.clear()
    gate.clear_session("default")
    gate._denial_tally.clear()
    reset_session_vars()
    for name in ("HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK", "HERMES_SESSION_PLATFORM", "HERMES_YOLO_MODE", "HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    yield
    gate._permanent_approved.clear()
    gate._denial_tally.clear()
    reset_session_vars()


# Turns Hermes starts by itself in a chat, and a webhook session: all resolve from ``unattended_mode``.
WAKE_TURNS = ["kanban_wake", "process_notification", "delegation_result"]
UNATTENDED = ["webhook", *WAKE_TURNS]
CONTEXTS = ["single_query", "cron", *UNATTENDED]


def _enter_unattended(ctx, monkeypatch):
    """Bind the session as the gateway does: approval surface flags on, which must not turn into a card."""
    monkeypatch.delenv("HERMES_INTERACTIVE", raising=False)
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")
    if ctx == "webhook":
        set_session_vars(platform="webhook", session_key="default")
        return
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    event = MessageEvent(text="wake", source=SessionSource(platform=Platform.TELEGRAM, chat_id="1"), internal=True)
    event.set_turn_origin(ctx)
    set_session_vars(platform="telegram", chat_id="1", session_key="default", turn_event=event)


def _enter(ctx, monkeypatch):
    if ctx in UNATTENDED:
        _enter_unattended(ctx, monkeypatch)
        return patch("hermes_cli.config.load_config_readonly",
                     return_value={"approvals": {"unattended_mode": "smart"}})
    if ctx == "single_query":
        monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
        getter = "approval.context._get_single_query_approval_mode"
    else:
        monkeypatch.setenv("HERMES_CRON_SESSION", "1")
        getter = "approval.context._get_cron_approval_mode"
    return patch(getter, return_value="smart")


def test_config_parses_smart():
    cfg = {"approvals": {"single_query_mode": "Smart", "cron_mode": "smart", "unattended_mode": " SMART "}}
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
        assert _get_single_query_approval_mode() == "smart"
        assert _get_cron_approval_mode() == "smart"
        assert _get_unattended_approval_mode() == "smart"


@pytest.mark.parametrize("value", [None, "", "smrt", "ask", True])
def test_an_unknown_unattended_mode_still_denies(value):
    with patch("hermes_cli.config.load_config_readonly", return_value={"approvals": {"unattended_mode": value}}):
        assert _get_unattended_approval_mode() == "deny"


@pytest.mark.parametrize("ctx", CONTEXTS)
def test_approve_runs_the_command(ctx, monkeypatch):
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value="approve") as v:
        result = check_all_command_guards(FLAGGED, "local")
    assert result["approved"] is True
    v.assert_called_once()


@pytest.mark.parametrize("ctx", CONTEXTS)
def test_escalate_blocks_with_handover_note(ctx, monkeypatch):
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value="escalate"):
        result = check_all_command_guards(FLAGGED, "local")
    assert result["approved"] is False
    assert "patch or write_file tool" in result["message"]


@pytest.mark.parametrize("ctx", CONTEXTS)
def test_deny_blocks_with_handover_note_and_counts(ctx, monkeypatch):
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value="deny"):
        result = check_all_command_guards(FLAGGED, "local")
        assert result["approved"] is False
        assert "patch or write_file tool" in result["message"]
        assert gate._denial_tally.get(gate.get_current_session_key()) == 1


@pytest.mark.parametrize("ctx", CONTEXTS)
@pytest.mark.parametrize("verdict", ["escalate", "deny"])
def test_refusal_is_reported_to_the_hooks(ctx, verdict, monkeypatch):
    calls = []
    monkeypatch.setattr(gate.approval_context, "_fire_approval_hook", lambda name, **kw: calls.append((name, kw)))
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value=verdict):
        result = check_all_command_guards(FLAGGED, "local")
    assert result["approved"] is False
    refusals = [kw for name, kw in calls if name == "post_approval_response" and kw["choice"] == "unattended_refused"]
    assert len(refusals) == 1
    assert refusals[0]["surface"] == "unattended" and verdict.upper() in refusals[0]["description"]
    assert refusals[0]["command"] == FLAGGED


@pytest.mark.parametrize("ctx", CONTEXTS)
def test_breaker_trips_after_repeated_denials(ctx, monkeypatch):
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value="deny"):
        for _ in range(3):
            result = check_all_command_guards(FLAGGED, "local")
    assert "circuit" in result["message"].lower() or "stop" in result["message"].lower()


@pytest.mark.parametrize("ctx", CONTEXTS)
def test_unflagged_command_never_reaches_the_guardian(ctx, monkeypatch):
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict") as v:
        assert check_all_command_guards("echo hello", "local")["approved"] is True
    v.assert_not_called()


@pytest.mark.parametrize("ctx", CONTEXTS)
@pytest.mark.parametrize("verdict,approved", [("approve", True), ("escalate", False), ("deny", False)])
def test_execute_code(ctx, verdict, approved, monkeypatch):
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value=verdict):
        result = check_execute_code_guard("print(1)", "local")
    assert result["approved"] is approved
    if not approved:
        assert "patch or write_file tool" in result["message"]


@pytest.mark.parametrize("ctx", CONTEXTS)
def test_human_only_actions_never_reach_the_guardian(ctx, monkeypatch):
    """Plugin escalations and gated writes show the guardian only a label, so smart blocks them like deny."""
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value="approve") as v:
        result = gate.request_tool_approval("send_payment", "payments need a person", rule_key="pay")
    assert result["approved"] is False
    v.assert_not_called()


@pytest.mark.parametrize("ctx", UNATTENDED)
@pytest.mark.parametrize("verdict", ["approve", "escalate", "deny"])
def test_an_unattended_turn_never_waits_for_a_person(ctx, verdict, monkeypatch):
    monkeypatch.setattr(gate, "_human_decision", lambda *a, **k: pytest.fail("asked a person in an unattended turn"))
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value=verdict):
        for result in (check_all_command_guards(FLAGGED, "local"), check_execute_code_guard("print(1)", "local")):
            assert result["approved"] is (verdict == "approve")
            assert result.get("status") != "pending_approval"


@pytest.mark.parametrize("ctx", ["cron", *UNATTENDED])
@pytest.mark.parametrize("command", ["git push origin main", "gh pr merge 5 --squash",
                                     "rm -rf /tmp/stuff && git push origin HEAD:main"])
def test_a_guardian_approval_does_not_open_remote_writes(ctx, command, monkeypatch):
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value="approve"):
        result = check_all_command_guards(command, "local")
    assert result["approved"] is False
    assert "remote repository" in result["message"]


@pytest.mark.parametrize("ctx", CONTEXTS)
def test_hardline_and_operator_deny_floors_never_reach_the_guardian(ctx, monkeypatch):
    monkeypatch.setattr(gate, "_match_user_deny_rule", lambda command: "never*" if command.startswith("never") else None)
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value="approve") as v:
        assert check_all_command_guards("rm -rf /", "local")["approved"] is False
        assert check_all_command_guards("never run this", "local")["approved"] is False
    v.assert_not_called()


@pytest.mark.parametrize("ctx", CONTEXTS)
def test_a_command_the_scan_could_not_finish_never_reaches_the_guardian(ctx, monkeypatch):
    monkeypatch.setattr(gate, "hardline_scan_incomplete", lambda command: True)
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value="approve") as v:
        assert check_all_command_guards(FLAGGED, "local")["approved"] is False
    v.assert_not_called()


@pytest.mark.parametrize("ctx", UNATTENDED)
@pytest.mark.parametrize("single_query,unattended", [("smart", "deny"), ("deny", "smart")])
def test_a_deny_in_a_stacked_context_beats_smart(ctx, single_query, unattended, monkeypatch):
    _enter_unattended(ctx, monkeypatch)
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    monkeypatch.setattr("approval.context._get_single_query_approval_mode", lambda: single_query)
    monkeypatch.setattr("approval.context._get_unattended_approval_mode", lambda: unattended)
    with patch.object(gate, "_smart_verdict", return_value="approve"):
        assert check_all_command_guards(FLAGGED, "local")["approved"] is False
        assert check_execute_code_guard("print(1)", "local")["approved"] is False
        assert gate.request_tool_approval("send_payment", "payments need a person")["approved"] is False


@pytest.mark.parametrize("ctx", CONTEXTS)
def test_browser_exec_shows_the_guardian_its_real_script(ctx, monkeypatch):
    """browser_exec passes a callable that also lists the workspace files its harness loads, and pins those
    files only when the result says someone reviewed them (``smart_approved``)."""
    with _enter(ctx, monkeypatch), patch.object(gate, "_smart_verdict", return_value="approve") as v:
        result = check_execute_code_guard(lambda: "print('from the workspace')", "local", tool="browser_exec")
    assert result["approved"] is True and result["smart_approved"] is True
    command, _, pattern_key, *_ = v.call_args.args
    assert command.startswith("browser_exec <<'PY'") and "print('from the workspace')" in command
    assert pattern_key == "browser_exec"


@pytest.mark.parametrize("mode", ["approve", "deny"])
def test_a_configured_answer_never_builds_the_browser_script(mode, monkeypatch):
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    monkeypatch.setattr("approval.context._get_cron_approval_mode", lambda: mode)
    result = check_execute_code_guard(lambda: pytest.fail("script built with nobody to read it"), "local",
                                      tool="browser_exec")
    assert result["approved"] is (mode == "approve")
