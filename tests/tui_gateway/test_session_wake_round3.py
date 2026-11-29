"""D-SW-11 production-ingress REDs; existing acceptance files remain frozen.

Reuse their real isolated mailbox, authority and board fixtures. These cases need
new methods because they cross the socket-error and process-loop wiring seams.
"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as notify
from hermes_cli.gateway_client import GatewayRPCError, rpc_error
from tests.tui_gateway.test_session_wake_delivery import finish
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


class SimulatedCrash(BaseException):
    """Process death bypasses ordinary delivery recovery."""


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["rpc-response-lost", "before-watcher-receipt"])
async def test_sw11_b1_mailbox_prefix_without_watcher_receipt(
    wake, board, monkeypatch, boundary
):
    from gateway.session_bot import deliver as authority_deliver
    from tui_gateway import session_wake

    task, before, events = subscribe(board, wake.sid)
    key = expected_id(board, task, wake.sid, events)
    loop = asyncio.get_running_loop()
    receipts, calls = [], []

    def rpc(home, payload):
        receipt = asyncio.run_coroutine_threadsafe(
            authority_deliver(wake.connection, payload), loop
        ).result(10)
        receipts.append(receipt)
        if boundary == "rpc-response-lost" and len(receipts) == 1:
            raise ConnectionResetError("synthetic lost response after authority commit")
        return receipt

    def deliver(home, sid, message, **kwargs):
        calls.append((kwargs["delivery_id"], message))
        return mailbox.deliver_to_session(home, sid, message, **kwargs)

    def crash(*args, **kwargs):
        raise SimulatedCrash("before watcher receipt")

    # Keep _authority_rpc itself: the loss occurs inside client.rpc, after its
    # rpc_started boundary. Only discovery and the socket/client hop are doubles.
    from hermes_cli import gateway_client

    @asynccontextmanager
    async def socket(*args, **kwargs):
        yield SimpleNamespace(subprotocol=gateway_client.GATEWAY_WS_PROTOCOL)

    class Client:
        def __init__(self, ws):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def rpc(self, method, **payload):
            assert method == "bot_relay.deliver"
            return rpc(wake.home, payload)

    monkeypatch.setattr(
        "hermes_cli.gateway_runtime.discover_gateway_endpoint",
        lambda *args, **kwargs: SimpleNamespace(state="ready", endpoint=object()),
    )
    monkeypatch.setattr(gateway_client, "_session_ticket", lambda *args: "synthetic")
    monkeypatch.setattr(
        gateway_client, "gateway_ws_target", lambda *args: ("ws://127.0.0.1", [])
    )
    monkeypatch.setattr(gateway_client, "GatewayClient", Client)
    monkeypatch.setattr("websockets.asyncio.client.connect", socket)
    if boundary == "before-watcher-receipt":
        with monkeypatch.context() as injection:
            injection.setattr(session_wake, "_write_wake_receipt", crash)
            with pytest.raises(SimulatedCrash, match="before watcher receipt"):
                await asyncio.to_thread(
                    tick, profile_home=wake.home, boards=[board], deliver=deliver
                )
    else:
        await asyncio.to_thread(
            tick, profile_home=wake.home, boards=[board], deliver=deliver
        )
    assert len(receipts) == 1
    await finish(wake, receipts[0])
    assert subs(board, task)[0]["last_event_id"] == before
    assert not session_wake._wake_receipt_path(wake.home, key).exists()
    record = mailbox.read_delivery_result(wake.home, key)
    assert record["admission_id"] == receipts[0]["admission_id"]
    conn = kbc.connect(board=board)
    try:
        with kb.write_txn(conn):
            kb._append_event(conn, task, "status", {"status": "ready"})
        _, pending = notify.unseen_events_for_sub(
            conn, task_id=task, platform="tui", chat_id=wake.sid
        )
    finally:
        conn.close()
    await asyncio.to_thread(
        tick, profile_home=wake.home, boards=[board], deliver=deliver
    )
    for receipt in receipts:
        await finish(wake, receipt)
    texts = [row["payload"]["text"] for _, row in wake.executed]
    assert sum("completed witness" in text for text in texts) == 1
    assert len(texts) == 2
    assert calls[-1][0] == expected_id(board, task, wake.sid, pending[len(events) :])
    assert "completed witness" not in calls[-1][1]
    assert subs(board, task)[0]["last_event_id"] == pending[-1].id
    assert (
        await asyncio.to_thread(
            tick, profile_home=wake.home, boards=[board], deliver=deliver
        )
        == []
    )
    assert len(calls) == 2


@pytest.mark.parametrize(
    "reason,expected",
    [
        ("invalid_params", "refused"),
        ("admission_conflict", "refused"),
        ("unknown_execution", "refused"),
        ("not_found", "final_removed"),
        ("profile_mismatch", "final_removed"),
        ("permission_denied", "final_removed"),
        ("session_busy", "retry"),
        ("storage_unavailable", "retry"),
    ],
)
def test_sw13_b2_wire_refusal_through_mailbox(
    local, board, monkeypatch, reason, expected
):
    from tui_gateway import session_wake

    task, before, events = subscribe(board, local.sid)
    calls, advances = [], []
    advance = session_wake._advance_cursor

    def observe_advance(*args, **kwargs):
        result = advance(*args, **kwargs)
        advances.append((args[-1], result))
        return result

    def authority(home, payload):
        calls.append(payload["id"])
        error = rpc_error({"code": 4001, "message": reason, "data": {"reason": reason}})
        assert isinstance(error, GatewayRPCError)
        raise error

    monkeypatch.setattr(mailbox, "authority_delivery", authority)
    monkeypatch.setattr(session_wake, "_advance_cursor", observe_advance)
    results = tick(
        profile_home=local.home, boards=[board], deliver=mailbox.deliver_to_session
    )
    assert len(calls) == 1
    rows = subs(board, task)
    if expected == "retry":
        assert [result.outcome for result in results] == ["retry"]
        assert rows[0]["last_event_id"] == before
        assert advances == []
        retry = tick(
            profile_home=local.home, boards=[board], deliver=mailbox.deliver_to_session
        )
        assert [result.outcome for result in retry] == ["retry"]
        assert subs(board, task)[0]["last_event_id"] == before
        assert advances == []
        assert calls == [calls[0], calls[0]]
    else:
        assert [(result.outcome, result.status) for result in results] == [
            (expected, reason)
        ]
        assert advances == [(events[-1].id, True)]
        assert (
            rows == []
            if expected == "final_removed"
            else (len(rows) == 1 and rows[0]["last_event_id"] == events[-1].id)
        )
        assert (
            tick(
                profile_home=local.home,
                boards=[board],
                deliver=mailbox.deliver_to_session,
            )
            == []
        )
        assert len(calls) == 1


def test_sw10_m1_process_loop_rechecks_live_registry(local, board, monkeypatch):
    import tui_gateway.server as gateway
    from tui_gateway import session_registry, session_wake

    task, before, _ = subscribe(board, local.sid)
    captured, calls, scans = {}, [], []

    class OneTick:
        def __init__(self):
            self.waits = 0

        def wait(self, interval):
            self.waits += 1
            return self.waits > 1

        def set(self):
            self.waits = 2

    def spawn(target, **kwargs):
        captured["loop"] = target
        return SimpleNamespace(start=lambda: None)

    original = notify.unseen_events_for_sub

    def unseen(*args, **kwargs):
        result = original(*args, **kwargs)
        with gateway._sessions_lock:
            gateway._sessions[local.sid] = {"session_key": local.sid}
        scans.append(True)
        return result

    def deliver(*args, **kwargs):
        calls.append(kwargs["delivery_id"])
        return {"status": "queued"}

    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: local.home)
    monkeypatch.setattr("agent.memory_provider.spawn_context_thread", spawn)
    monkeypatch.setattr(session_wake, "threading", SimpleNamespace(Event=OneTick))
    monkeypatch.setattr(session_wake, "_boards_to_scan", lambda boards: [board])
    monkeypatch.setattr(session_wake, "_default_deliver", lambda: deliver)
    monkeypatch.setattr(notify, "unseen_events_for_sub", unseen)
    stop = session_registry.start_process_kanban_wake()
    try:
        captured["loop"]()
    finally:
        stop()
        with gateway._sessions_lock:
            gateway._sessions.pop(local.sid, None)
    assert scans == [True]
    assert calls == []
    assert subs(board, task)[0]["last_event_id"] == before
