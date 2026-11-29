"""D-SW-12: unknown wire outcomes must not acknowledge kanban events.

Existing round-3 refusal tests stay frozen. Reuse their isolated fixtures, but
exercise the complementary non-refusal vocabulary through the real mailbox.
"""

import pytest

from hermes_cli.gateway_client import GatewayRPCError, rpc_error
from tests.tui_gateway.test_session_wake_kanban_watch import (
    expected_id,
    subs,
    subscribe,
    tick,
)
from tools import bot_live_delivery as mailbox

pytest_plugins = (
    "tests.gateway.test_session_bot_retry",
    "tests.tui_gateway.test_session_wake_delivery",
    "tests.tui_gateway.test_session_wake_kanban_watch",
)


@pytest.mark.parametrize(
    "frame,reason",
    [
        pytest.param(
            {"code": -32603, "message": "internal error"},
            "request_failed",
            id="dispatch-crash",
        ),
        pytest.param(
            {
                "code": -32601,
                "message": "unknown method: bot_relay.deliver",
                "data": {"reason": "unknown_method"},
            },
            "unknown_method",
            id="unknown-method",
        ),
        pytest.param({}, "request_failed", id="bare-error"),
    ],
)
def test_sw12_b3_unknown_wire_outcome_retries_same_id(
    local, board, monkeypatch, frame, reason
):
    task, before, events = subscribe(board, local.sid)
    original_subs = subs(board, task)
    key = expected_id(board, task, local.sid, events)
    calls, authority_calls, observations = [], [], []

    error = rpc_error(frame)
    assert isinstance(error, GatewayRPCError)
    assert (error.data.get("reason") or str(error)) == reason

    def authority(home, payload):
        authority_calls.append(payload["id"])
        raise rpc_error(frame)

    def deliver(*args, **kwargs):
        calls.append(kwargs["delivery_id"])
        return mailbox.deliver_to_session(*args, **kwargs)

    monkeypatch.setattr(mailbox, "authority_delivery", authority)
    # Observe both ticks before asserting so RED also exposes a suppressed resend,
    # not merely the first incorrect outcome label.
    for _ in range(2):
        call_count = len(calls)
        results = tick(profile_home=local.home, boards=[board], deliver=deliver)
        rows = subs(board, task)
        observations.append(
            {
                "deliver_calls": len(calls) - call_count,
                "outcomes": [result.outcome for result in results],
                "cursor": rows[0]["last_event_id"] if rows else None,
                "subscription_unchanged": rows == original_subs,
            }
        )

    expected = {
        "deliver_calls": 1,
        "outcomes": ["retry"],
        "cursor": before,
        "subscription_unchanged": True,
    }
    assert (observations, calls, authority_calls) == (
        [expected, expected],
        [key, key],
        [key, key],
    ), "unknown authority outcome must keep the cursor and resend the identical id"
